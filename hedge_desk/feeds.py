"""Public market data and one optional outbound notification channel."""

import json
import math
import os
from datetime import datetime
from http.client import HTTPException
from urllib.parse import urlencode
from urllib.request import Request, urlopen

DAY = 86400
DATA_ERRORS = (OSError, HTTPException, ValueError, KeyError, IndexError, TypeError, ArithmeticError)


def request(url, data=None):
    req = Request(url, data=data, headers={"User-Agent": "hedge-desk/1.0"})
    with urlopen(req, timeout=10) as response:
        return json.load(response)


def live_price(symbol, now):
    """The last Coinbase trade, refused unless it is under 5 minutes old."""
    row = request(f"https://api.exchange.coinbase.com/products/{symbol}-USD/ticker")
    if abs(datetime.fromisoformat(row["time"]).timestamp() - now) > 300:
        raise ValueError("stale price")
    return row["price"]


def candles(symbol, now):
    """31 completed UTC daily closes and the current day price."""
    today = now // DAY * DAY
    for source in ("Binance", "Coinbase"):
        try:
            if source == "Binance":
                rows = request(f"https://api.binance.com/api/v3/klines?symbol={symbol}USDT&interval=1d&limit=32")
                closes = {int(row[0]) // 1000: row[4] for row in rows}
            else:
                rows = request(f"https://api.exchange.coinbase.com/products/{symbol}-USD/candles?granularity=86400")
                closes = {int(row[0]): row[4] for row in rows}
                if today not in closes and today - DAY in closes and now - today < 3600:
                    # The new day's candle comes minutes late; that gap would restart the 72 hour count every night.
                    closes[today] = live_price(symbol, now)
            prices = [float(closes[today - i * DAY]) for i in range(31, -1, -1)]
            if all(math.isfinite(p) and p > 0 for p in prices):
                return prices, source
        except DATA_ERRORS:
            continue
    raise ValueError(f"{symbol}: missing price or incomplete history (Binance, Coinbase)")


def scan():
    """Every online Coinbase USD coin: last price, 24h change, 24h dollar volume and volume against its 30d average."""
    try:
        products = request("https://api.exchange.coinbase.com/products")
        stats = request("https://api.exchange.coinbase.com/products/stats")
        online = {p["id"]: p["base_currency"] for p in products
                  if p["quote_currency"] == "USD" and p["status"] == "online" and not p["trading_disabled"]}
    except DATA_ERRORS as exc:
        raise ValueError(f"market scan failed: {exc}") from None
    coins = {}
    for market, symbol in online.items():
        try:
            day, month = stats[market]["stats_24hour"], stats[market]["stats_30day"]
            last, start, volume = float(day["last"]), float(day["open"]), float(day["volume"])
            coin = {"price": last, "change": (last / start - 1) * 100, "volume": last * volume,
                    "surge": volume / (float(month["volume"]) / 30)}
        except DATA_ERRORS:
            continue  # A coin with no trades has no numbers; it is not a candidate.
        if last > 0 and all(map(math.isfinite, coin.values())):
            coins[symbol] = coin
    if not coins:
        raise ValueError("market scan failed: no coins")
    return coins


def funding(symbol, now):
    """Return annualized short-side cost in percentage points and market name."""
    for source in ("Binance", "OKX"):
        try:
            if source == "Binance":
                market = f"{symbol}USDT"
                row = request(f"https://fapi.binance.com/fapi/v1/premiumIndex?symbol={market}")
                rate, timestamp, hours = float(row["lastFundingRate"]), int(row["time"]), 8
                if row["symbol"] != market:
                    continue
            else:
                market = f"{symbol}-USDT-SWAP"
                row = request(f"https://www.okx.com/api/v5/public/funding-rate?instId={market}")["data"][0]
                rate, timestamp = float(row["fundingRate"]), int(row["ts"])
                hours = (int(row["nextFundingTime"]) - int(row["fundingTime"])) / 3600000
                if row["instId"] != market or not 0 < hours <= 24:
                    continue
            # Positive funding is paid by longs to shorts.
            cost = -rate * 100 * 365 * 24 / hours
            if math.isfinite(cost) and abs(timestamp / 1000 - now) <= 300:
                return cost, f"{source} {market}"
        except DATA_ERRORS:
            continue
    raise ValueError(f"{symbol}: no fresh funding (Binance, OKX)")


def push(message):
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    chat = os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat:
        print(message, flush=True)
        return
    body = urlencode({"chat_id": chat, "text": message}).encode()
    # Never log the URL or a Telegram exception, it could include the token.
    try:
        result = request(f"https://api.telegram.org/bot{token}/sendMessage", body)
        if isinstance(result, dict) and result.get("ok") is True:
            return
    except DATA_ERRORS:
        pass
    raise ValueError("Telegram delivery unconfirmed")
