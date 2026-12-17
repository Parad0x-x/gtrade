"""Grok Bot or a local Ollama model as the decision maker. Only a strict JSON answer is accepted."""

import json
import math
import re
import secrets
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from urllib.request import Request, urlopen

from . import feeds
from .strategy import trigger

BRIDGE = Path(__file__).with_name("grokbot.mjs")
WAIT_S = 180
RETRY_S = 300
MIN_VOLUME = 1_000_000  # Dollars a day; thinner coins cannot be traded near their quoted price.
ACTIONS = {"HEDGE", "HOLD", "CLOSE"}
LOCAL = "ollama:"  # GROK_BOT ollama:<model> asks a free model on this PC instead of Grok Bot.


@dataclass(frozen=True)
class Call:
    action: str
    hedge_pct: float
    reason: str
    picks: tuple[str, ...] = ()


def shortlist(coins, held):
    """Liquid coins you do not hold, leaving out dollar-pegged ones: top movers up, then unusual volume."""
    liquid = {s: c for s, c in coins.items() if c["volume"] >= MIN_VOLUME and s not in held
              and not (0.97 < c["price"] < 1.03 and abs(c["change"]) < 0.5)}
    movers = sorted(liquid, key=lambda s: -liquid[s]["change"])[:8]
    busy = sorted(liquid, key=lambda s: -liquid[s]["surge"])[:8]
    return len(liquid), {s: liquid[s] for s in dict.fromkeys(movers + busy)}


def scan(db, held, now):
    coins = feeds.scan()
    liquid, picks = shortlist(coins, held)
    result = {"ts": now, "scanned": len(coins), "up": sum(c["change"] > 0 for c in coins.values()),
              "liquid": liquid, "shortlist": picks}
    with db:
        db.execute("DELETE FROM scans")
        db.execute("INSERT INTO scans VALUES (?,?)", (now, json.dumps(result)))
    return result


def with_trend(picks, now):
    """Only coins with full price history can be marked later, so the rest are never offered to Grok."""
    out = {}
    for s, c in picks.items():
        try:
            closes, _ = feeds.candles(s, now)
        except ValueError:
            continue
        out[s] = {"price_usd": c["price"], "day_pct": round(c["change"], 1),
                  "week_pct": round((closes[-1] / closes[-8] - 1) * 100, 1),
                  "month_pct": round((closes[-1] / closes[-31] - 1) * 100, 1),
                  "volume_usd_m": round(c["volume"] / 1e6, 1), "volume_vs_avg": round(c["surge"], 1)}
    return out


def bridge(*args, timeout):
    if not BRIDGE.exists():
        raise ValueError("The Grok Bot link is not part of this version. Use settings.local.txt or settings.small.txt")
    node = shutil.which("node")
    if not node:
        raise ValueError("Node.js is not installed")
    try:
        result = subprocess.run([node, str(BRIDGE), *args], capture_output=True, encoding="utf-8", errors="replace",
                                stdin=subprocess.DEVNULL, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ValueError("Grok Bot did not answer in time") from None
    if result.returncode:
        raise ValueError((result.stderr.strip() or "Grok Bot bridge failed")[-300:])
    return result.stdout


def bots():
    return [name for name in bridge("--list", timeout=60).splitlines() if name.strip()]


def ask_local(model, prompt):
    """One answer from Ollama on this PC. Nothing leaves it, and the graphics memory is freed straight after."""
    shape = {"type": "object", "required": ["ticket", "action", "hedge_pct", "into", "reason"], "properties": {
        "ticket": {"type": "string"}, "action": {"type": "string", "enum": sorted(ACTIONS)}, "hedge_pct": {"type": "number"},
        "into": {"type": "array", "items": {"type": "string"}}, "reason": {"type": "string"}}}
    body = {"model": model, "prompt": prompt, "stream": False, "format": shape, "keep_alive": 0,
            "options": {"temperature": 0, "num_ctx": 8192}}
    try:
        with urlopen(Request("http://127.0.0.1:11434/api/generate", json.dumps(body).encode(),
                             {"Content-Type": "application/json"}), timeout=WAIT_S) as response:
            return json.load(response)["response"]
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError(f"The local model did not answer. Check that Ollama is running and has {model}") from None


def ask(bot, prompt, ticket):
    if bot.startswith(LOCAL):
        return ask_local(bot.removeprefix(LOCAL), prompt)
    return bridge(bot, prompt, str(WAIT_S), ticket, timeout=WAIT_S + 60)


def parse(reply, ticket, offered=(), most=3):
    # The ticket ties the answer to this question, so an older chat message can never be acted on.
    for raw in reversed(re.findall(r"\{[^{}]*\}", reply)):
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if data.get("ticket") != ticket:
            continue
        action, pct, reason = data.get("action"), data.get("hedge_pct"), data.get("reason")
        if action not in ACTIONS or not isinstance(reason, str) or not reason.strip():
            break
        if action != "HEDGE":
            pct = 0
        elif isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct) or pct <= 0:
            break
        picks = data.get("into", []) if action == "HEDGE" else []
        if not isinstance(picks, list) or len(picks) > most or len(set(map(str, picks))) != len(picks) \
                or any(p not in offered for p in picks):
            break
        return Call(action, pct, " ".join(reason.split())[:200], tuple(picks))
    raise ValueError("No usable answer")


def question(settings, metrics, prices, changes, slot, floating, market, offered, ticket, advice=None):
    facts = {
        "coins": {s: {"price_usd": prices[s], "today_pct": round(changes[s] * 100, 2), "value_usd": round(v, 4),
                      "beta_to_btc": round(metrics.betas[s], 2)} for s, v in metrics.values.items()},
        "book_usd": round(metrics.book, 4),
        "below_30d_peak_pct": round(metrics.dd, 2),
        "volatility_7d_annual_pct": round(metrics.vol, 2),
        "simple_rule_says": trigger(metrics, settings) or "calm",
        "open_hedge": {"profit_usd": round(floating, 4), "legs": json.loads(slot["quantities"]),
                       "at_prices": json.loads(slot["prices"])} if slot else None,
        "market": {"coins_scanned": market["scanned"], "coins_up_today": market["up"], "shortlist": offered},
        "max_hedge_pct": settings.max_hedge_pct,
    } | ({"coach": advice} if advice else {})
    into = ("into must be []." if not settings.grok_picks else
            "into says where that money goes: [] keeps it in USDC, the only choice that really lowers risk, or name up to "
            f"{settings.grok_picks} symbols from market.shortlist, split equally, if you expect them to beat my coins after costs.")
    coach = ("coach is a small model trained on years of daily prices, with its record on years it had not seen. If passed_tests or "
             "enough_data is false, treat its suggestion as a weak hint. You still decide. " if advice else "")
    # One line: the bridge types this into the chat box, where a newline could send early.
    return (
        "HEDGE DESK CHECK. This is a paper simulation. Do not place, prepare or approve any trade, and do not touch any "
        "wallet or account. You decide whether my spot crypto should be hedged right now. Use these live numbers"
        f"{'' if settings.grok_bot.startswith(LOCAL) else ', and read public news or X if it helps'}: {json.dumps(facts)} "
        f"{coach}"
        "Choose HEDGE to open a hedge (only if open_hedge is null), CLOSE to end the open one, or HOLD to change nothing. "
        "A hedge sells hedge_pct of the book from my coins into USDC, and closing it buys them back; each way costs about 1 "
        f"percent in fees. {into} In legs, positive amounts were sold and negative were bought. "
        "hedge_pct is above 0 and at most max_hedge_pct; use 0 for HOLD and CLOSE. "
        "Reply with one JSON object and nothing else, with these keys: "
        f'ticket (exactly "{ticket}"), action, hedge_pct, into, reason (one plain sentence under 160 characters).'
    )


def due(db, settings, signal, now):
    last = db.execute("SELECT * FROM calls ORDER BY ts DESC, rowid DESC LIMIT 1").fetchone()
    if not last:
        return True
    wait = min(RETRY_S, settings.grok_every_s) if last["error"] else settings.grok_every_s
    return now - last["ts"] >= wait or (not last["error"] and signal != last["signal"])


def consult(db, settings, metrics, prices, changes, slot, floating, market, now, advice=None):
    """Ask and journal. Returns (call, error); exactly one is set."""
    ticket, call, error = secrets.token_hex(3), None, None
    try:
        offered = with_trend(market["shortlist"], now) if settings.grok_picks else {}
        prompt = question(settings, metrics, prices, changes, slot, floating, market, offered, ticket, advice)
        call = parse(ask(settings.grok_bot, prompt, ticket), ticket, offered, settings.grok_picks)
    except (OSError, ValueError) as exc:
        error = str(exc)
    with db:
        db.execute("INSERT INTO calls VALUES (?,?,?,?,?,?,?)",
                   (now, call and call.action, call and call.hedge_pct, call and call.reason,
                    trigger(metrics, settings), error, json.dumps(call.picks if call else [])))
    return call, error
