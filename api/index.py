"""Vercel entry: the desk page's API as one serverless function, polling on demand instead of in a loop."""

import json
import shutil
import sqlite3
import sys
import time
from contextlib import closing
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hedge_desk.app import state  # noqa: E402
from hedge_desk.book import confirm_flat, connect  # noqa: E402
from hedge_desk.desk import poll  # noqa: E402
from hedge_desk.strategy import Settings  # noqa: E402

# shortcut: /tmp is per instance and wiped on cold start, so history falls back to the seed; add a hosted DB to keep it.
DB = Path("/tmp/hedge.db")
SEED = ROOT / "deploy" / "seed.db"
PORTFOLIO = str(ROOT / "deploy" / "portfolio.csv")
SETTINGS = Settings.load(ROOT / "settings.grok.txt")
status = {"polling": False, "last_poll": None, "error": None}


def open_db():
    if not DB.exists() and SEED.exists():
        shutil.copy(SEED, DB)
    return closing(connect(str(DB)))


def poll_now():
    if SETTINGS.mode == "LIVE":
        status["error"] = "LIVE polls run from the terminal: python -m hedge_desk run"
        return
    try:
        with open_db() as db:
            poll(db, SETTINGS, PORTFOLIO)
        status["error"] = None
    except (OSError, ValueError, sqlite3.Error) as exc:
        status["error"] = str(exc)
    status["last_poll"] = int(time.time())


class handler(BaseHTTPRequestHandler):
    def reply(self, code, body):
        data = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path.split("?")[0] != "/api/state":
            return self.send_error(404)
        with open_db() as db:
            last = db.execute("SELECT max(ts) FROM snapshots WHERE mode=?", (SETTINGS.mode,)).fetchone()[0]
        # No loop runs between requests, so a page load past the interval is what triggers the next poll.
        if not last or time.time() - last >= SETTINGS.poll_s:
            poll_now()
        with open_db() as db:
            self.reply(200, state(db, SETTINGS, status))

    def do_POST(self):
        if self.headers.get("X-Hedge-Desk") != "1":
            return self.send_error(403)
        path = self.path.split("?")[0]
        if path == "/api/poll":
            poll_now()
            return self.reply(202, {"ok": True})
        if path.startswith("/api/flat/"):
            try:
                with open_db() as db:
                    confirm_flat(db, int(path.rsplit("/", 1)[1]))
            except (ValueError, sqlite3.Error) as exc:
                return self.reply(400, {"error": str(exc)})
            return self.reply(200, {"ok": True})
        self.send_error(404)
