import csv
import json
import math
import sys
import time
from concurrent.futures import ThreadPoolExecutor

from . import coach, feeds, grok
from .book import kill, paper_ready
from .feeds import DAY
from .strategy import ESTIMATED_FEE_PCT, hedge_size, measure, portfolio, trigger


PRICE_WORKERS = 3


def watch(holdings, instrument, legs, now, parallel):
    symbols = set(holdings) | {"BTC"} | set(legs)
    if instrument == "ETH-PERP":
        symbols.add("ETH")
    series, sources = {}, {}
    if parallel:
        # Keep the four coins plus BTC within the two-minute desk's polling budget.
        with ThreadPoolExecutor(max_workers=PRICE_WORKERS) as pool:
            pending = {s: pool.submit(feeds.candles, s, now) for s in sorted(symbols)}
            for symbol, future in pending.items():
                series[symbol], sources[symbol] = future.result()
    else:
        for symbol in sorted(symbols):
            series[symbol], sources[symbol] = feeds.candles(symbol, now)
    return series, sources


def opening_legs(holdings, prices, metrics, settings, target):
    if settings.hedge_instrument == "USDC":
        risky = metrics.book - metrics.values.get("USDC", 0)
        if risky <= 0:
            return {}
        fraction = min(target / risky, 1)
        return {s: math.floor(q * fraction * 1e12) / 1e12
                for s, q in holdings.items() if s != "USDC"}
    symbol = settings.hedge_instrument.split("-")[0]
    # Round down to 0.001 base units for either supported perp.
    return {symbol: math.floor(target / prices[symbol] * 1000) / 1000}


def order_text(mode, action, market, legs, prices, reason, dd, vol):
    # Positive legs are coins sold by the hedge, negative legs are coins Grok rotated into.
    amounts, bought = (", ".join(f"{abs(q):.12f}".rstrip("0").rstrip(".") + f" {s}" for s, q in legs.items() if (q > 0) == sold)
                       for sold in (True, False))
    value = sum(prices[s] * q for s, q in legs.items() if q > 0)
    if market == "USDC":
        order = f"SELL {amounts} for USDC" if action == "OPEN" else f"BUY {amounts} with USDC"
        if bought:
            order = f"{order}, then BUY {bought} with it" if action == "OPEN" else f"SELL {bought} for USDC, then {order}"
    else:
        side = "SELL short" if action == "OPEN" else "BUY reduce-only"
        order = f"{market} {side} {amounts}"
    return (f"{mode} · {action} proposal: {order} at market (~${value:,.2f}). "
            f"{reason}, DD {dd:.2f}%, vol {vol:.2f}%. No order sent.")


def paper_fee(legs, prices, pct):
    return sum(abs(q) * prices[s] for s, q in legs.items()) * pct / 100


def record_mark(db, now, settings, book_key, metrics, slot, legs, series):
    prices = {s: data[-1] for s, data in series.items()}
    floating = total = None
    if settings.mode == "PAPER":
        entry = json.loads(slot["prices"]) if slot else {}
        floating = sum(q * (entry[s] - prices[s]) for s, q in legs.items())
        if slot and (settings.paper_fee_pct or "paper_fee" in slot.keys()):
            paid = slot["paper_fee"] if "paper_fee" in slot.keys() else 0
            floating -= paid + paper_fee(legs, prices, settings.paper_fee_pct)
        realized = db.execute("SELECT total(realized) FROM proposals WHERE mode='PAPER'").fetchone()[0]
        total = realized + floating
    detail = {s: {"price": prices[s], "change": prices[s] / series[s][-2] - 1,
                  "value": metrics.values.get(s), "beta": metrics.betas.get(s)} for s in series}
    db.execute("""
        INSERT INTO snapshots(ts, mode, holdings, book, dd, vol, hedge_pnl, poll_s, detail)
        VALUES (?,?,?,?,?,?,?,?,?)
    """, (now, settings.mode, book_key, metrics.book, metrics.dd, metrics.vol, total,
          settings.poll_s, json.dumps(detail)))
    return floating


def authorize_live(db, now):
    if not paper_ready(db, now):
        reason = "need 72 hours of PAPER coverage"
    elif not sys.stdin.isatty() or input("Proposals only. Type LIVE ON: ") != "LIVE ON":
        reason = "LIVE ON not confirmed interactively"
    else:
        db.live_confirmed = True
        return True
    with db:
        kill(db, now, "LIVE", "GATE", reason)
    return False


def poll(db, settings, path, now=None):
    if settings.mode == "LIVE" and not db.live_confirmed:
        if not authorize_live(db, int(time.time()) if now is None else now):
            return False
    # Serialize the slot check, daily limit and journal write across local processes.
    with db:
        db.execute("BEGIN IMMEDIATE")
        now = int(time.time()) if now is None else now
        seen = _mark(db, settings, path, now)
        message = _propose(db, settings, now, *seen) if seen and settings.engine == "rules" else None
    if seen and settings.engine == "grok":
        # Grok can take minutes, so ask with no transaction open.
        message = _grok_poll(db, settings, now, *seen)
    if message:
        # Journal before notifying. An ambiguous network failure must not duplicate an order idea.
        try:
            feeds.push(message)
        except (ValueError, OSError):
            with db:
                kill(db, now, settings.mode, "PUSH", "delivery unconfirmed", "see report")
    return True


def _grok_poll(db, settings, now, slot, legs, holdings, prices, changes, metrics, floating):
    if settings.rule_opens and not slot:
        # The simple rule opens; the model is only asked once a hedge is open, to close it.
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM proposals WHERE mode=? AND slot IS NOT NULL", (settings.mode,)).fetchone():
                return kill(db, now, settings.mode, "RISK", "hedge changed while asking")
            return _propose(db, settings, now, slot, legs, holdings, prices, changes, metrics, floating)
    try:
        market = grok.scan(db, holdings, now)
    except ValueError as exc:
        with db:
            return kill(db, now, settings.mode, "WATCHER", "no data", str(exc))
    total = db.execute("SELECT hedge_pnl FROM snapshots WHERE mode=? ORDER BY ts DESC, rowid DESC LIMIT 1", (settings.mode,)).fetchone()[0]
    advice = coach.advise(db, settings, metrics, holdings, bool(slot), total, now)
    if not grok.due(db, settings, trigger(metrics, settings), now):
        with db:
            kill(db, now, settings.mode, "GROK", "between checks")
        return None
    call, error = grok.consult(db, settings, metrics, prices, changes, slot, floating, market, now, advice)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if error:
            return kill(db, now, settings.mode, "GROK", "no answer", error)
        if call.action == "HOLD" or (call.action == "HEDGE") == bool(slot):
            return kill(db, now, settings.mode, "GROK", "grok holds", call.reason)
        held = db.execute("SELECT id FROM proposals WHERE mode=? AND slot IS NOT NULL", (settings.mode,)).fetchone()
        if (held and held["id"]) != (slot and slot["id"]):
            return kill(db, now, settings.mode, "RISK", "hedge changed while asking")
        prices = prices | {s: market["shortlist"][s]["price"] for s in call.picks}
        return _propose(db, settings, now, slot, legs, holdings, prices, changes, metrics, floating, call)


def _mark(db, settings, path, now):
    mode = settings.mode

    def stop(seat, reason, detail=""):
        kill(db, now, mode, seat, reason, detail)

    slot = db.execute("SELECT * FROM proposals WHERE mode=? AND slot IS NOT NULL", (mode,)).fetchone()
    legs = json.loads(slot["quantities"]) if slot else {}
    instrument = slot["instrument"] if slot else settings.hedge_instrument
    try:
        holdings = path() if callable(path) else portfolio(path)
        if settings.allowed:
            for symbol in sorted(set(holdings) | set(legs)):
                if symbol not in settings.allowed:
                    return stop("WATCHER", f"{symbol} is outside ALLOWED_COINS")
        series, sources = watch(holdings, instrument, legs, now, parallel=bool(settings.allowed))
        prices = {s: data[-1] for s, data in series.items()}
    except (OSError, ValueError, csv.Error, IndexError) as exc:
        return stop("WATCHER", "no data", str(exc))

    book_key = json.dumps(holdings, sort_keys=True)
    prior = db.execute("""
        SELECT max(book) FROM snapshots WHERE mode=? AND holdings=? AND ts BETWEEN ? AND ?
    """, (mode, book_key, now - 30 * DAY, now)).fetchone()[0]
    try:
        metrics = measure(holdings, series, prior or 0)
    except (ValueError, ArithmeticError) as exc:
        return stop("MEASURE", "no data", str(exc))
    dd, vol = metrics.dd, metrics.vol
    for s in sorted(series):
        detail = ""
        if s in holdings:
            detail = f" value ${metrics.values[s]:,.2f} beta {metrics.betas[s]:.3f}"
        print(f"{s} ({sources[s]}) ${prices[s]:,.2f}{detail}")
    print(f"{mode} · book ${metrics.book:,.2f} | drawdown {dd:.2f}% | 7d vol {vol:.2f}%")

    floating = record_mark(db, now, settings, book_key, metrics, slot, legs, series)
    changes = {s: data[-1] / data[-2] - 1 for s, data in series.items()}
    return slot, legs, holdings, prices, changes, metrics, floating


def _propose(db, settings, now, slot, legs, holdings, prices, changes, metrics, floating, call=None):
    mode, dd, vol = settings.mode, metrics.dd, metrics.vol
    instrument = slot["instrument"] if slot else settings.hedge_instrument

    def stop(seat, reason, detail=""):
        kill(db, now, mode, seat, reason, detail)

    reason = f"{'Local model' if settings.grok_bot.startswith(grok.LOCAL) else 'Grok'}: {call.reason}" if call else trigger(metrics, settings)
    target = min(call.hedge_pct, settings.max_hedge_pct) / 100 * metrics.book if call else hedge_size(metrics, settings)
    if slot and call:
        if mode == "PAPER" and settings.min_hold_h > 0 and now - slot["ts"] < settings.min_hold_h * 3600:
            # Compare the same sold basket at both prices, excluding coins bought in a rotation.
            entry = json.loads(slot["prices"])
            sold = sum(q * entry[s] for s, q in legs.items() if q > 0)
            buyback = sum(q * prices[s] for s, q in legs.items() if q > 0)
            if not 0 < sold < math.inf or not 0 < buyback < math.inf:
                return stop("RISK", "no data", "invalid hedge value")
            # Remove floating point noise at the strict profit and inclusive stop boundaries.
            move = round(100 * (buyback / sold - 1), 12)
            profitable = move < -2 * (settings.paper_fee_pct or ESTIMATED_FEE_PCT)
            stopped = 0 < settings.hold_stop_pct <= move
            if not profitable and not stopped:
                return stop("RISK", "minimum hold", f"held {(now - slot['ts']) / 3600:.2f}h, price move {move:+.2f}%")
        action, market = "UNWIND", slot["market"]
    elif slot:
        if slot["slot"] == "awaiting flat":
            return stop("RISK", "awaiting flat confirmation")
        # A volatility-only hedge must not churn while the entry signal persists.
        if dd >= settings.unwind_pct or (slot["reason"] == "volatility" and reason):
            return stop("RISK", "hedge already open")
        action, reason, market = "UNWIND", f"recovery of #{slot['id']}", slot["market"]
    elif not reason:
        return stop("TRIGGER", "calm")
    else:
        action, market = "OPEN", "USDC"
        try:
            legs = opening_legs(holdings, prices, metrics, settings, target)
        except (ArithmeticError, ValueError):
            return stop("HEDGER", "no data", "invalid exposure")
        if not legs or min(legs.values()) <= 0:
            return stop("HEDGER", "no executable exposure")
        if call and call.picks:
            each = sum(q * prices[s] for s, q in legs.items()) / len(call.picks)
            legs |= {s: -math.floor(each / prices[s] * 1e12) / 1e12 for s in call.picks}

    count = db.execute("SELECT count(*) FROM proposals WHERE mode=? AND ts>=?",
                       (mode, now // DAY * DAY)).fetchone()[0]
    if count >= settings.daily_max_proposals:
        return stop("RISK", "daily cap")
    if action == "OPEN" and instrument != "USDC":
        try:
            cost, market = feeds.funding(next(iter(legs)), now)
        except ValueError as exc:
            return stop("RISK", "no data", str(exc))
        print(f"{market} short funding cost {cost:.2f}% APR")
        if cost > settings.max_funding_apr:
            return stop("RISK", "funding too costly")

    message = order_text(mode, action, market, legs, prices, reason, dd, vol)
    if len(message) > 4096:
        return stop("PUSH", "message too long")
    if slot:
        state = "awaiting flat" if mode == "LIVE" else None
        db.execute("UPDATE proposals SET slot=? WHERE id=?", (state, slot["id"]))
    proposal = db.execute("""
        INSERT INTO proposals(ts, mode, action, reason, instrument, market, quantities,
                              prices, message, realized, slot, parent)
        VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
    """, (now, mode, action, reason, instrument, market, json.dumps(legs),
          json.dumps({s: prices[s] for s in legs}), message, floating if slot else None,
          None if slot else "open", slot["id"] if slot else None))
    if mode == "PAPER" and settings.paper_fee_pct:
        # Keep the actual charge even if the rate changes. Leave other books untouched.
        if not db.execute("SELECT 1 FROM pragma_table_info('proposals') WHERE name='paper_fee'").fetchone():
            db.execute("ALTER TABLE proposals ADD COLUMN paper_fee REAL DEFAULT 0")
        fee = paper_fee(legs, prices, settings.paper_fee_pct)
        db.execute("UPDATE proposals SET paper_fee=? WHERE id=?", (fee, proposal.lastrowid))
        if not slot:
            # The mark precedes the decision. Reserve buying back at the same price immediately.
            db.execute("""UPDATE snapshots SET hedge_pnl=hedge_pnl-?
                          WHERE rowid=(SELECT max(rowid) FROM snapshots WHERE mode='PAPER' AND ts=?)""",
                       (2 * fee, now))
    return message
