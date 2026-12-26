"""A small Q-learning coach. It learns when holding a hedge paid off, and tells Grok. It never opens, closes or sends anything."""

import json
import math
import os
import random
import time
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path
from statistics import fmean, stdev

from . import feeds
from .book import connect
from .feeds import DAY

MODEL = Path(__file__).resolve().parent.parent / "coach.json"
COINS = ("BTC", "ETH", "SOL", "LTC", "ADA", "LINK", "DOGE", "AVAX", "XRP", "BCH")
FEE = 0.012  # Coinbase's fee each way on small orders.
GAMMA = 0.95  # Looks about 20 days ahead.
EPOCHS = 8
TEST_YEARS = 5
LIVE_WEIGHT = 5  # The desk's own days are few, so each one counts as this many market days.
MIN_SEEN = 100  # Fewer past days than this in a situation is not enough to advise.
EDGE = 0.005  # Leave the hedge off only when the past says that beats hedging by at least this much log growth.
MIN_EDGE_PCT = 1  # Passing needs this much more yearly growth than always hedging; a tie is not a pass.
VERSION = 2  # Situations include the 30 day trend and breadth. Older models do not match them.
MAX_AGE = 7 * DAY


def bucket(dd, vol, trend, trend30=0, breadth=None):
    """The situation: how far below the 30d peak, how wild the last week was, which way the last week and month went,
    and how many of the training coins rose over the week (x when unknown)."""
    wide = "x" if breadth is None else sum(breadth >= x for x in (1 / 3, 2 / 3))
    return (f"{sum(dd >= x for x in (5, 15, 30))}{sum(vol >= x for x in (40, 80))}{sum(trend >= x for x in (-5, 5))}"
            f"{sum(trend30 >= x for x in (-10, 10))}{wide}")


def breadth(closes):
    """{day: share of coins above their close 7 days earlier}, only for days with at least 3 coins."""
    up = {}
    for prices in closes.values():
        for day, price in prices.items():
            if day - 7 * DAY in prices:
                up.setdefault(day, []).append(price > prices[day - 7 * DAY])
    return {day: fmean(v) for day, v in up.items() if len(v) >= 3}


def reward(ret, held, hold, size):
    """Growth of the book over a day with the hedge, minus its growth without one, after fees."""
    fee = FEE * size * (held != hold)
    return math.log((1 - fee) * (1 + ret * (1 - size * hold)) / (1 + ret))


def days(closes, wide=None):
    """[(day, situation, return over the next day, drawdown, vol)], each using only prices known on that day."""
    rows, out = sorted(closes.items()), []
    for i in range(31, len(rows) - 1):
        window = [p for _, p in rows[i - 31:i + 1]]
        if rows[i + 1][0] - rows[i - 31][0] != 32 * DAY:
            continue  # A gap in the history is not a price move.
        price, past = window[-1], window[:-1]
        peak = max(window[-31:])
        vol = stdev(b / a - 1 for a, b in zip(past[-8:], past[-7:])) * math.sqrt(365) * 100
        dd = 100 * (peak - price) / peak
        situation = bucket(dd, vol, (price / past[-7] - 1) * 100, (price / window[1] - 1) * 100, (wide or {}).get(rows[i][0]))
        out.append((rows[i][0], situation, rows[i + 1][1] / price - 1, dd, vol))
    return out


def steps(rows):
    return [(a[1], a[2], b[1]) for a, b in zip(rows, rows[1:]) if b[0] - a[0] == DAY]


def learn(moves, size, seed=1):
    """Q-learning over past days. Our trades do not move the market, so each day teaches both choices from both positions."""
    rng, q, seen = random.Random(seed), {}, {}
    moves = [(s, after, [[reward(ret, held, hold, size) for hold in (0, 1)] for held in (0, 1)]) for s, ret, after in moves]
    for s, after, _ in moves:
        seen[s] = seen.get(s, 0) + 1
        q.setdefault(s, [[0.0, 0.0], [0.0, 0.0]])
        q.setdefault(after, [[0.0, 0.0], [0.0, 0.0]])
    visits = dict.fromkeys(q, 0)
    for _ in range(EPOCHS):
        rng.shuffle(moves)
        for s, after, gains in moves:
            visits[s] += 1
            rate = visits[s] ** -0.7
            ahead = [GAMMA * max(q[after][hold]) for hold in (0, 1)]
            for held in (0, 1):
                row = q[s][held]
                for hold in (0, 1):
                    row[hold] += rate * (gains[held][hold] + ahead[hold] - row[hold])
    return {"q": q, "seen": seen}


def choose(model, situation, held):
    """1 to hold a hedge, 0 to hold none. Hedged unless the past clearly says no hedge does better."""
    if model["seen"].get(situation, 0) < MIN_SEEN:
        return 1
    none, hedge = model["q"][situation][held]
    return int(none - hedge <= EDGE)


def run(rows, pick, size):
    """(growth against no hedge, worst fall with the hedge, worst fall without)"""
    held, total, values, plain = 0, 0.0, [0.0], [0.0]
    for row in rows:
        hold = pick(row, held)
        gain = reward(row[2], held, hold, size)
        total, held = total + gain, hold
        plain.append(plain[-1] + math.log(1 + row[2]))
        values.append(plain[-1] + total)

    def fall(path):
        top, worst = path[0], 0.0
        for v in path:
            top = max(top, v)
            worst = max(worst, 1 - math.exp(v - top))
        return worst * 100
    return total, fall(values), fall(plain)


def exam(history, settings, size):
    """Walk forward: for each recent year, learn only from the years before it, then score that unseen year."""
    end, out = max(rows[-1][0] for rows in history.values()), []

    def rule(row, held):
        if held:
            return int(row[3] >= settings.unwind_pct)
        return int(row[3] > settings.drawdown_trigger_pct or row[4] > settings.vol_trigger_pct)

    for back in range(TEST_YEARS, 0, -1):
        start, stop = end - back * 365 * DAY, end - (back - 1) * 365 * DAY
        # The day before the test starts already contains the first test price, so it is left out.
        model = learn([m for rows in history.values() for m in steps([r for r in rows if r[0] < start - DAY])], size)
        tests = [t for rows in history.values() if len(t := [r for r in rows if start <= r[0] < stop]) > 300]
        coach = [run(t, lambda row, held: choose(model, row[1], held), size) for t in tests]
        rules = [run(t, rule, size) for t in tests]
        always = [run(t, lambda row, held: 1, size) for t in tests]
        out.append({"to": datetime.fromtimestamp(stop, UTC).strftime("%Y-%m"),
                    "coach": (math.exp(fmean(r[0] for r in coach)) - 1) * 100,
                    "rules": (math.exp(fmean(r[0] for r in rules)) - 1) * 100,
                    "always": (math.exp(fmean(r[0] for r in always)) - 1) * 100,
                    "fall": fmean(r[1] for r in coach), "fall_unhedged": fmean(r[2] for r in coach)})
    return out


def download(now, coins=None):
    """(rows per coin, breadth by day) from every completed daily close Coinbase has for each coin, up to 10 years."""
    today, every = now // DAY * DAY, {}

    def iso(ts):
        return datetime.fromtimestamp(ts, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    for coin in coins or COINS:
        closes, end = {}, today - DAY
        while end > today - 3650 * DAY:
            try:
                page = feeds.request(f"https://api.exchange.coinbase.com/products/{coin}-USD/candles?granularity=86400"
                                     f"&start={iso(end - 299 * DAY)}&end={iso(end)}")
                fresh = {int(r[0]): float(r[4]) for r in page}
            except feeds.DATA_ERRORS as exc:
                raise ValueError(f"coach could not download {coin} history: {exc}") from None
            if not fresh:
                break
            if not all(math.isfinite(p) and p > 0 for p in fresh.values()):
                raise ValueError(f"coach got a bad {coin} price")
            closes |= fresh
            end -= 300 * DAY
            time.sleep(0.12)  # Stay under Coinbase's public limit.
        every[coin] = closes
    wide = breadth(every)
    history = {coin: rows for coin, closes in every.items() if (rows := days(closes, wide))}
    if not history:
        raise ValueError("coach has no price history")
    return history, wide


def own_days(db):
    """Pairs of this desk's own daily readings about a day apart with the same holdings."""
    rows = db.execute("SELECT * FROM coach ORDER BY day").fetchall()
    return [(a, b) for a, b in zip(rows, rows[1:])
            if a["holdings"] == b["holdings"] and 18 * 3600 <= b["ts"] - a["ts"] <= 30 * 3600]


def train(db_path, settings, now=None):
    now = int(time.time()) if now is None else now
    size = settings.max_hedge_pct / 100
    history, wide = download(now, settings.allowed)
    with closing(connect(db_path)) as db:
        own = [(a["situation"], b["book"] / a["book"] - 1, b["situation"]) for a, b in own_days(db)]
    model = learn([m for rows in history.values() for m in steps(rows)] + own * LIVE_WEIGHT, size)
    tests = exam(history, settings, size)
    model |= {"ts": now, "size": size, "days": sum(map(len, history.values())), "coins": len(history), "own_days": len(own),
              "since": datetime.fromtimestamp(min(rows[0][0] for rows in history.values()), UTC).year, "tests": tests,
              "passed": passed(tests), "version": VERSION,
              # shortcut: breadth is the last completed day's, at most a day old with daily retraining; fetch live closes if it ever matters.
              "breadth": wide[max(wide)] if wide else None}
    if settings.allowed:
        model["allowed_coins"] = settings.allowed_coins
    temporary = MODEL.with_suffix(".tmp")
    temporary.write_text(json.dumps(model), encoding="utf-8")
    os.replace(temporary, MODEL)
    return model


def passed(tests):
    """Useful only if it beat no hedge and the simple rules overall, always hedging by MIN_EDGE_PCT a year, and no hedge in
    most unseen years."""
    total = {k: sum(math.log(1 + t[k] / 100) for t in tests) for k in ("coach", "rules", "always")}
    edge = len(tests) * math.log(1 + MIN_EDGE_PCT / 100)
    return (total["coach"] > max(0, total["rules"], total["always"] + edge)
            and sum(t["coach"] > 0 for t in tests) > len(tests) / 2)


def load(settings=None):
    try:
        model = json.loads(MODEL.read_text(encoding="utf-8"))
        if model and model.get("version") != VERSION:
            return None
        if settings and model and model.get("allowed_coins", "") != settings.allowed_coins:
            return None
        return model
    except (OSError, ValueError):
        return None


def advise(db, settings, metrics, holdings, hedged, hedge_pnl, now):
    """What the coach would do now with its record, or None without a current model. Also writes down today's reading to learn from."""
    model = load(settings)
    situation = bucket(metrics.dd, metrics.vol, metrics.trend, metrics.trend30, model and model.get("breadth"))
    usable = model and now - model["ts"] <= MAX_AGE and model["size"] == settings.max_hedge_pct / 100
    want = choose(model, situation, int(hedged)) if usable else None
    with db:
        db.execute("INSERT OR REPLACE INTO coach VALUES (?,?,?,?,?,?,?)", (
            now // DAY, now, json.dumps(holdings, sort_keys=True), situation, metrics.book, hedge_pnl, want))
    if not usable:
        return None
    seen = model["seen"].get(situation, 0)
    return {"suggests": "HOLD" if want == int(hedged) else "HEDGE" if want else "CLOSE",
            "days_like_this": seen, "enough_data": seen >= MIN_SEEN, **record(db, model)}


def record(db, model):
    tests = model["tests"]
    growth = {k: (math.exp(fmean(math.log(1 + t[k] / 100) for t in tests)) - 1) * 100 for k in ("coach", "rules", "always")}
    held, mine, desk, count = 0, 0.0, 0.0, 0
    for a, b in own_days(db):
        if a["want"] is None:
            continue
        ret = b["book"] / a["book"] - 1
        mine += reward(ret, held, a["want"], model["size"])
        desk += math.log(max(1e-9, 1 + (b["hedge_pnl"] - a["hedge_pnl"]) / b["book"]))  # A loss over the whole book must not crash the page.
        held, count = a["want"], count + 1
    return {"passed_tests": model["passed"], "tested_years": len(tests), "years_it_beat_no_hedge": sum(t["coach"] > 0 for t in tests),
            "yearly_gain_vs_no_hedge_pct": round(growth["coach"], 1), "simple_rule_yearly_gain_pct": round(growth["rules"], 1),
            "always_hedged_yearly_gain_pct": round(growth["always"], 1),
            "yearly_edge_vs_always_hedged_pct": round((1 + growth["coach"] / 100) / (1 + growth["always"] / 100) * 100 - 100, 1),
            "avg_worst_fall_pct": round(fmean(t["fall"] for t in tests), 1),
            "avg_worst_fall_unhedged_pct": round(fmean(t["fall_unhedged"] for t in tests), 1),
            "live_days": count, "live_gain_pct": round((math.exp(mine) - 1) * 100, 2),
            "desk_live_gain_before_fees_pct": round((math.exp(desk) - 1) * 100, 2)}


def summary(db, model):
    """For the page and the command line."""
    if not model:
        return None
    last = db.execute("SELECT * FROM coach ORDER BY day DESC LIMIT 1").fetchone()
    return {"ts": model["ts"], "days": model["days"], "coins": model["coins"], "since": model["since"], "tests": model["tests"],
            "want": last and last["want"], "seen": model["seen"].get(last["situation"], 0) if last else 0, **record(db, model)}
