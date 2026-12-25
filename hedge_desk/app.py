"""Local web app: serves the desk page and its JSON, and polls on the settings interval."""

import ctypes
import json
import os
import sqlite3
import threading
import time
import traceback
from contextlib import closing
from dataclasses import replace
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path

from . import coach, feeds, grok
from .book import confirm_flat, connect, paper_coverage, paper_ready
from .connect import Connections
from .desk import poll
from .feeds import DAY
from .trade import Trader

APAC_END = 9 * 3600  # Seconds after midnight UTC, exclusive.
PAGE = Path(__file__).with_name("static") / "index.html"
LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}
PROXIED = ("X-Forwarded-For", "Forwarded", "Tailscale-User-Login")


def rows(db, sql, *args):
    return [dict(r) for r in db.execute(sql, args)]


def apac_score(db):
    # Use the full book, including the mark just before midnight. Never bridge missing data.
    marks = db.execute("""SELECT ts, holdings, hedge_pnl, poll_s FROM snapshots
                          WHERE mode='PAPER' ORDER BY ts, rowid""")
    score = 0.0
    for a, b in pairwise(marks):
        if (b["ts"] % DAY < APAC_END and b["poll_s"] and b["ts"] - a["ts"] <= 2 * b["poll_s"] + 60
                and b["holdings"] and a["holdings"] == b["holdings"]
                and a["hedge_pnl"] is not None and b["hedge_pnl"] is not None):
            score += b["hedge_pnl"] - a["hedge_pnl"]
    return score


def state(db, settings, status):
    now = int(time.time())
    marks = rows(db, """
        SELECT ts, book, dd, vol, hedge_pnl, holdings, detail FROM snapshots
        WHERE mode=? AND ts>=? ORDER BY ts
    """, settings.mode, now - 30 * DAY)
    for m in marks:
        m["detail"] = json.loads(m["detail"]) if m["detail"] else None
        m["holdings"] = json.loads(m["holdings"]) if m["holdings"] else None
    proposals = rows(db, "SELECT * FROM proposals WHERE mode=? ORDER BY id DESC LIMIT 50", settings.mode)
    for p in proposals:
        p["quantities"] = json.loads(p["quantities"])
    result = {
        "now": now,
        "settings": {k: v for k, v in vars(settings).items() if v or k not in (
            "paper_fee_pct", "intraday", "allowed_coins", "min_hold_h", "hold_stop_pct", "own_record", "rule_opens")},
        "status": status,
        "marks": marks,
        "proposals": proposals,
        "stops": rows(db, "SELECT * FROM kills WHERE mode=? ORDER BY ts DESC, rowid DESC LIMIT 100", settings.mode),
        "calls": rows(db, "SELECT * FROM calls ORDER BY ts DESC, rowid DESC LIMIT 20"),
        "misses": db.execute("SELECT count(*) FROM calls WHERE rowid > (SELECT coalesce(max(rowid), 0) FROM calls WHERE error IS NULL)").fetchone()[0],
        "answered": db.execute("SELECT max(ts) FROM calls WHERE error IS NULL").fetchone()[0],
        "scan": json.loads((db.execute("SELECT result FROM scans").fetchone() or ["null"])[0]),
        "coach": coach.summary(db, coach.load(settings)),
        "realized": db.execute("SELECT total(realized) FROM proposals WHERE mode=?", (settings.mode,)).fetchone()[0],
    }
    if settings.mode == "PAPER" and settings.paper_fee_pct:
        # The activity list only includes the latest 50 proposals.
        paper = rows(db, """SELECT count(*) AS total, min(ts) AS first_trade, count(CASE WHEN ts>=? THEN 1 END) AS today,
                                   count(CASE WHEN ts % ? < ? THEN 1 END) AS apac_trades
                            FROM proposals WHERE mode='PAPER'""", now // DAY * DAY, DAY, APAC_END)[0]
        paper["apac_vs_holding"] = apac_score(db)
        paper["fees"] = db.execute("SELECT total(paper_fee) FROM proposals WHERE mode='PAPER'").fetchone()[0] \
            if proposals and "paper_fee" in proposals[0] else 0
        result["paper"] = paper
    return result


def awake(on):
    """While real trading is on, keep Windows from sleeping, so a real hedge can still be bought back. Applies to this thread."""
    if os.name == "nt":
        ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | (0x1 if on else 0))  # ES_CONTINUOUS, ES_SYSTEM_REQUIRED


def only_one(folder):
    """One desk per data folder. Two would each keep their own limits and both trade, doubling every limit."""
    handle = open(Path(folder) / "desk.lock", "a+")
    handle.seek(0)
    try:
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise SystemExit(f"Another desk is already running from {folder}. Close it first.") from None
    return handle  # The lock lasts while this stays open, so until the process ends.


def serve(db_path, settings, portfolio, host, port):
    connections = Path(db_path).with_name("connections.json")
    if settings.intraday and settings.grok_bot.startswith(grok.LOCAL) and connections.exists():
        raise ValueError("Use a separate folder without saved connections for this paper test desk")
    running = only_one(Path(db_path).parent)  # noqa: F841
    lock = threading.Lock()
    status = {"polling": False, "last_poll": None, "error": None}
    wake = threading.Event()
    links = Connections(connections)
    trader = Trader(Path(db_path).with_name("trades.db"))
    base, base_db = settings, Path(db_path)
    note = {"ts": None, "text": None, "bad": False}  # What automatic mode last did.

    def current():
        """Settings, book file and holdings source for the saved connections. Each mix keeps its own paper book."""
        now, name = base, base_db.stem
        if "grok_bot" in links.saved:
            bot = links.saved["grok_bot"]
            now = replace(base, engine="grok", grok_bot=bot) if bot else replace(base, engine="rules")
        if now.engine != base.engine:
            name += f"-{now.engine}"
        if links.saved.get("coinbase"):
            if links.saved.get("trading"):
                now = replace(now, grok_picks=0)  # Real hedges only go to USDC, so the paper book must too.
            # One paper book per Coinbase portfolio: results on one never unlock trading on another.
            return now, str(base_db.with_name(f"{name}-coinbase-{links.saved['account'][:8]}{base_db.suffix}")), held
        return now, str(base_db.with_name(name + base_db.suffix)), portfolio

    def held():
        with trader.lock:  # No order can be sent between reading the balances and adding back what is hedged.
            return links.holdings(trader.sold)

    def last_prices(db):
        row = db.execute("SELECT detail FROM snapshots WHERE mode='PAPER' ORDER BY ts DESC LIMIT 1").fetchone()
        return {s: d["price"] for s, d in json.loads(row[0] or "{}").items()} if row else {}

    def accounts(db, settings):
        out = links.public(settings) | {"sample": not links.saved.get("coinbase") and Path(portfolio).name == "sample.csv",
                                        "grok": grok.BRIDGE.exists()}  # The installer and public repo leave the Grok Bot bridge out.
        if out["coinbase"]:
            out |= {"paper_s": paper_coverage(db, int(time.time())), "note": note,
                    "real": trader.summary(links.saved["account"], last_prices(db))}
        return out

    def open_hedge(db, db_path):
        row = db.execute("SELECT * FROM proposals WHERE mode='PAPER' AND slot IS NOT NULL AND instrument='USDC'").fetchone()
        return row and {"id": row["id"], "ts": row["ts"], "quantities": json.loads(row["quantities"]),
                        "copied": links.saved.get("copied") == [Path(db_path).name, row["id"]]}

    def follow(settings, db_path, started):
        """After a poll with good data, copy what the desk just did to Coinbase if the user left automatic mode on."""
        if not links.public(base)["auto"] or settings.mode != "PAPER":
            return
        name = Path(db_path).name
        try:
            with closing(connect(db_path)) as db:
                if (db.execute("SELECT max(ts) FROM snapshots WHERE mode='PAPER'").fetchone()[0] or 0) < started:
                    return  # No data is never a pass.
                slot = open_hedge(db, db_path) if paper_ready(db, int(time.time())) else None
                prices, copied = last_prices(db), links.saved.get("copied") or [None, 0]
                # Buy back only when the very hedge that was copied has closed, not because the book was switched.
                closed = copied[0] == name and db.execute("SELECT 1 FROM proposals WHERE id=? AND slot IS NULL", (copied[1],)).fetchone()

            def commit(kind):
                if not links.public(base)["auto"]:
                    raise ValueError("Automatic trading was paused, so nothing was sent")
                if kind == "OPEN":
                    links.save(copied=[name, slot["id"]])  # Before sending, so one hedge can never be opened twice.

            key, account = links.key()
            kind = trader.follow(key, account, slot, closed, prices, commit)
            if not kind:
                return
            text, bad = "Sent the hedge to Coinbase" if kind == "OPEN" else "Bought back on Coinbase", False
        except (OSError, ValueError, sqlite3.Error) as exc:
            text, bad = str(exc), True
        if text != note["text"] or not bad:  # One message per problem, not one every poll.
            try:
                feeds.push(f"REAL · {text}")
            except (OSError, ValueError):
                pass
        note.update(ts=int(time.time()), text=text, bad=bad)

    def trade(action, body):
        """Review prices a ticket and sends nothing; approve sends the ticket the user just saw."""
        if not links.public(base)["trading"]:
            raise ValueError("Trading is off")
        settings, db_path, _ = current()
        with closing(connect(db_path)) as db:
            slot, prices, ready = open_hedge(db, db_path), last_prices(db), paper_ready(db, int(time.time()))
        key, account = links.key()
        if action == "approve":
            if slot and (trader.ticket or {}).get("kind") == "OPEN":
                links.save(copied=[Path(db_path).name, slot["id"]])
            trader.approve(key, account, body.get("id"), slot and slot["id"])
            return {"ok": True}
        if trader.summary(account, prices)["open"]:
            return trader.prepare(key, account, "CLOSE")
        if not slot:
            raise ValueError("The desk has no open hedge to copy")
        if settings.mode != "PAPER" or not ready:
            raise ValueError("Real trades need 72 hours of paper results in this book first")
        return trader.prepare(key, account, "OPEN", slot, prices)

    def link(action, body):
        if base.grok_bot.startswith(grok.LOCAL):
            # Its trade limits would be counted apart from the main desk's, so one account could be traded twice.
            raise ValueError("This is a paper test desk. Connect accounts on the main desk")
        if action in ("/api/trade/review", "/api/trade/approve"):
            return trade(action.rsplit("/", 1)[1], body)
        if action == "grok/bots":
            return {"bots": grok.bots()}
        if action == "grok":
            if base.mode != "PAPER":
                raise ValueError("Grok is paper only")
            if body.get("bot") not in grok.bots():
                raise ValueError("No bot with that name in Grok Bot")
            links.save(grok_bot=body["bot"])
        elif action == "grok/off":
            links.save(grok_bot=None)
        elif action == "coinbase":
            links.connect_coinbase(body.get("key"))
        elif action == "trading":
            if not links.saved.get("coinbase") or base.mode != "PAPER":
                raise ValueError("Connect Coinbase view only first, with the desk in PAPER")
            with closing(connect(current()[1])) as db:
                if not paper_ready(db, int(time.time())):
                    raise ValueError("Trading needs 72 hours of paper results on your own coins first")
            if body.get("confirm") != "LIVE ON":
                raise ValueError("Type LIVE ON first, exactly like that")
            links.connect_coinbase(body.get("key"), trading=True)
        elif action == "auto":
            if not links.public(base)["trading"]:
                raise ValueError("Trading is off")
            links.save(auto=body.get("on") is True)
            return {"ok": True}
        elif action == "coinbase/off":
            links.save(coinbase=None, trading=False, auto=False)
            links.known.clear()  # Another portfolio may follow; measure its coins afresh.
            links.skipped = []
        else:
            return None
        wake.set()
        return {"ok": True}

    def poll_now():
        settings, db_path, portfolio = current()
        if settings.mode == "LIVE":
            # LIVE consent is typed in a terminal, never clicked in a page.
            status["error"] = "LIVE polls run from the terminal: python -m hedge_desk run"
            return
        with lock:
            status["polling"], started = True, int(time.time())
            try:
                with closing(connect(db_path)) as db:
                    poll(db, settings, portfolio)
                status["error"] = None
                follow(settings, db_path, started)
            except (OSError, ValueError, sqlite3.Error) as exc:
                status["error"] = str(exc)
            finally:
                status["polling"] = False
                status["last_poll"] = int(time.time())

    def loop():
        while True:
            began = time.monotonic()
            try:
                awake(links.public(base)["trading"])
                poll_now()
            except Exception as exc:  # Never let one odd error end polling for good: show it and poll again.
                traceback.print_exc()
                status.update(error=f"Unexpected error: {exc!r}"[:300], polling=False)
            # A slow answer counts toward the interval, or it would leave a gap that restarts the 72 hours.
            wake.wait(max(0, settings.poll_s - (time.monotonic() - began)))
            wake.clear()

    def study():
        """Retrain the coach once a day. If it fails, the last model keeps working until it is a week old."""
        while True:
            settings, db_path, _ = current()
            model = coach.load(settings)
            if settings.engine == "grok" and (not model or time.time() - model["ts"] >= DAY or model["size"] != settings.max_hedge_pct / 100):
                try:
                    coach.train(db_path, settings)
                except Exception as exc:  # The coach only advises; it must never stop the desk.
                    print(f"Coach not updated: {exc}")
            time.sleep(1800)

    # One extra exact name, for a private proxy on this PC such as Tailscale Serve, plus its short
    # MagicDNS form (pc for pc.tailnet.ts.net), which only resolves inside the tailnet.
    remote = links.saved.get("remote_host") or ""
    allowed = LOCAL_HOSTS | {host, remote, remote.split(".")[0]} - {""}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def guard(self):
            # Block DNS rebinding and cross-site posts: only our own page may call the API.
            name = (self.headers.get("Host") or "").rsplit(":", 1)[0]
            if name not in allowed:
                self.send_error(403)
                return False
            return True

        def reply(self, code, body, kind="application/json"):
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(code)
            self.send_header("Content-Type", kind)
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if not self.guard():
                return
            if self.path == "/":
                return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
            if self.path == "/api/state":
                settings, db_path, _ = current()
                with closing(connect(db_path)) as db:
                    return self.reply(200, state(db, settings, status) | {"connections": accounts(db, settings)})
            self.send_error(404)

        def do_POST(self):
            # Read the body before any refusal. Otherwise Windows can reset the connection before the client reads the answer.
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            raw = self.rfile.read(size) if 0 < size <= 20000 else b""
            if not self.guard():
                return
            if self.headers.get("X-Hedge-Desk") != "1":
                return self.send_error(403)
            if self.path == "/api/poll":
                if lock.locked():
                    return self.reply(409, {"error": "A poll is already running"})
                wake.set()
                return self.reply(202, {"ok": True})
            if self.path.startswith(("/api/connect/", "/api/trade/")):
                # Keys and trades only on this computer. A proxy such as Tailscale Serve connects from 127.0.0.1 too, so its headers count.
                if self.client_address[0] != "127.0.0.1" or any(h in self.headers for h in PROXIED):
                    return self.reply(403, {"error": "Connect accounts on the computer that runs the desk"})
                try:
                    if not 0 < size <= 20000:
                        raise ValueError("Request too large")
                    body = json.loads(raw)
                    if not isinstance(body, dict):
                        raise ValueError("Bad request")
                    result = link(self.path.removeprefix("/api/connect/"), body)
                except (OSError, ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error) as exc:
                    return self.reply(400, {"error": str(exc)})
                return self.reply(200, result) if result else self.send_error(404)
            if self.path.startswith("/api/flat/"):
                try:
                    with closing(connect(current()[1])) as db:
                        confirm_flat(db, int(self.path.rsplit("/", 1)[1]))
                except (ValueError, sqlite3.Error) as exc:
                    return self.reply(400, {"error": str(exc)})
                return self.reply(200, {"ok": True})
            self.send_error(404)

    threading.Thread(target=loop, daemon=True).start()
    threading.Thread(target=study, daemon=True).start()
    server = ThreadingHTTPServer((host, port), Handler)
    print(f"gtrade app on http://{'localhost' if host in LOCAL_HOSTS else host}:{port} ({settings.mode})")
    if host not in LOCAL_HOSTS:
        print("Warning: reachable from your network with no login. Use only on a network you trust.")
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0
