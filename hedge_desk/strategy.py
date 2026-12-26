import csv
import math
import re
from dataclasses import MISSING, dataclass, fields
from itertools import pairwise
from statistics import covariance, stdev, variance


ESTIMATED_FEE_PCT = 1.2


@dataclass(frozen=True)
class Settings:
    mode: str
    poll_s: int
    drawdown_trigger_pct: float
    vol_trigger_pct: float
    hedge_ratio: float
    hedge_instrument: str
    max_hedge_pct: float
    max_funding_apr: float
    unwind_pct: float
    daily_max_proposals: int
    engine: str = "rules"
    grok_bot: str = "Hedge"
    grok_every_s: int = 3600
    grok_picks: int = 3
    paper_fee_pct: float = 0
    intraday: int = 0
    allowed_coins: str = ""
    min_hold_h: float = 0
    hold_stop_pct: float = 0
    own_record: int = 0
    rule_opens: int = 0

    @property
    def allowed(self):
        return tuple(self.allowed_coins.split(",")) if self.allowed_coins else ()

    @classmethod
    def load(cls, path="settings.txt"):
        types = {f.name: f.type for f in fields(cls)}
        values = {}
        with open(path, encoding="utf-8-sig") as file:
            for line in file:
                line = line.partition("#")[0].strip()
                if not line:
                    continue
                key, raw = line.replace("=", " ").split()
                key = key.lower()
                if key not in types or key in values:
                    raise ValueError(f"Unknown or duplicate setting: {key}")
                value = types[key](raw)
                if not isinstance(value, str) and not math.isfinite(value):
                    raise ValueError(f"Non-finite setting: {key}")
                values[key] = value
        if missing := {f.name for f in fields(cls) if f.default is MISSING} - values.keys():
            raise ValueError(f"Missing settings: {sorted(missing)}")
        s = cls(**values)
        if s.mode not in {"PAPER", "LIVE"} or s.hedge_instrument not in {
            "BTC-PERP", "ETH-PERP", "USDC"
        }:
            raise ValueError("Invalid MODE or HEDGE_INSTRUMENT")
        if s.engine not in {"rules", "grok"} or s.grok_every_s < s.poll_s or not 0 <= s.grok_picks <= 3:
            raise ValueError("Invalid ENGINE or GROK_EVERY_S")
        if s.engine == "grok" and s.mode != "PAPER":
            raise ValueError("ENGINE grok is PAPER only")
        if any(not re.fullmatch("[A-Z0-9]{1,16}", coin) for coin in s.allowed) or len(set(s.allowed)) != len(s.allowed):
            raise ValueError("Invalid ALLOWED_COINS")
        if not 0 <= s.paper_fee_pct <= 5 or s.intraday not in (0, 1):
            raise ValueError("Invalid PAPER_FEE_PCT or INTRADAY")
        if s.own_record not in (0, 1) or s.rule_opens not in (0, 1):
            raise ValueError("Invalid OWN_RECORD or RULE_OPENS")
        if not 0 <= s.min_hold_h <= 168 or not 0 <= s.hold_stop_pct <= 50:
            raise ValueError("Invalid MIN_HOLD_H or HOLD_STOP_PCT")
        if not (1 <= s.poll_s <= 3600 and s.daily_max_proposals >= 1
                and 0 < s.unwind_pct < s.drawdown_trigger_pct <= 100
                and s.vol_trigger_pct > 0 and s.max_funding_apr >= 0
                and 0 < s.max_hedge_pct <= 100 and 0 < s.hedge_ratio <= 1):
            raise ValueError("Invalid limits in settings.txt")
        return s


def portfolio(path):
    holdings = {}
    with open(path, encoding="utf-8-sig", newline="") as file:
        rows = csv.reader(file, strict=True)
        if next(rows, None) != ["symbol", "quantity"]:
            raise ValueError("Expected symbol,quantity header")
        for symbol, quantity in rows:
            symbol = symbol.strip().upper()
            qty = float(quantity)
            if not re.fullmatch("[A-Z0-9]{1,16}", symbol) or symbol in holdings:
                raise ValueError("Invalid or duplicate symbol")
            if not math.isfinite(qty) or qty <= 0:
                raise ValueError("Expected positive finite quantity")
            holdings[symbol] = qty
    if not holdings:
        raise ValueError("Empty portfolio")
    return holdings


def returns(prices):
    return [b / a - 1 for a, b in pairwise(prices)]


def beta(asset, btc):
    if len(asset) != 31 or len(btc) != 31:
        raise ValueError("Need 31 aligned daily closes")
    benchmark = returns(btc)
    return covariance(returns(asset), benchmark) / variance(benchmark)


def drawdown(value, peak):
    return 100 * (peak - value) / peak


@dataclass
class Measures:
    values: dict[str, float]
    betas: dict[str, float]
    dd: float
    vol: float
    trend: float = 0  # Percent over the last 7 days.
    trend30: float = 0  # Percent over the last 30 days.

    @property
    def book(self):
        return sum(self.values.values())


def measure(holdings, series, prior_peak=0):
    # The final point is today's live mark, never a completed daily return.
    values = {s: q * series[s][-1] for s, q in holdings.items()}
    betas = {s: beta(series[s][:-1], series["BTC"][:-1]) for s in holdings}
    history = [sum(q * series[s][i] for s, q in holdings.items()) for i in range(31)]
    book = sum(values.values())
    dd = drawdown(book, max(book, prior_peak, *history[-30:]))
    vol = stdev(returns(history[-8:])) * math.sqrt(365) * 100
    if not all(map(math.isfinite, [book, dd, vol, *betas.values()])) or book <= 0:
        raise ValueError("Invalid portfolio metrics")
    return Measures(values, betas, dd, vol, (book / history[-7] - 1) * 100, (book / history[1] - 1) * 100)


def trigger(m, settings):
    if m.dd > settings.drawdown_trigger_pct:
        return "drawdown"
    if m.vol > settings.vol_trigger_pct:
        return "volatility"
    return None


def hedge_size(m, settings):
    if settings.hedge_instrument == "USDC":
        exposure = m.book - m.values.get("USDC", 0)
    else:
        exposure = sum(value * m.betas[s] for s, value in m.values.items())
    return min(max(0, exposure) * settings.hedge_ratio, m.book * settings.max_hedge_pct / 100)
