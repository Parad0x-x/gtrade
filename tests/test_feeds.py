import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from hedge_desk.feeds import DAY, candles, funding, push, scan

NOW = DAY * 100
LIVE = {"price": "100", "time": "1970-04-11T00:00:00Z"}


@patch("hedge_desk.feeds.request")
class FeedTests(unittest.TestCase):
    def test_coinbase_fallback_aligns_dates(self, request):
        rows = [[NOW - i * DAY, 0, 0, 0, 100 - i] for i in range(32)]
        request.side_effect = [OSError("451"), rows, LIVE]
        self.assertEqual(candles("BTC", NOW), (list(range(69, 101)), "Coinbase"))

    def test_constant_tokens_use_coinbase_usd_candles_and_ticker(self, request):
        for symbol in ("LINK", "UNI", "AAVE"):
            with self.subTest(symbol):
                rows = [[NOW - i * DAY, 0, 0, 0, 100 - i] for i in range(1, 32)]
                request.side_effect = [OSError("451"), rows, LIVE]
                self.assertEqual(candles(symbol, NOW), (list(range(69, 101)), "Coinbase"))
                base = f"https://api.exchange.coinbase.com/products/{symbol}-USD"
                self.assertEqual([c.args[0] for c in request.call_args_list[-2:]],
                                 [base + "/candles?granularity=86400", base + "/ticker"])

    def test_stale_or_nonfinite_prices_rejected(self, request):
        rows = [[NOW - i * DAY, 0, 0, 0, 1] for i in range(1, 33)]
        stale = {"price": "1", "time": "1970-04-10T23:50:00Z"}
        request.side_effect = [[], rows, stale, [], [[NOW - DAY, 0, 0, 0, "NaN"], *rows[1:]], LIVE]
        for _ in range(2):
            with self.assertRaises(ValueError):
                candles("BTC", NOW)

    def test_todays_price_is_the_live_trade_not_the_candle(self, request):
        rows = [[NOW - i * DAY, 0, 0, 0, 100 - i] for i in range(1, 33)]
        live = {"price": "105", "time": "1970-04-11T05:00:30.123456789Z"}
        request.side_effect = [[], [[NOW, 0, 0, 0, 50], *rows], live]  # A frozen candle for today is ignored.
        self.assertEqual(candles("BTC", NOW + 5 * 3600)[0], [*range(69, 100), 105])
        request.side_effect = [[], rows, live]  # No candle for today yet, at any hour.
        self.assertEqual(candles("BTC", NOW + 5 * 3600)[0], [*range(69, 100), 105])
        request.side_effect = [[], rows[1:], live]  # Yesterday's close is missing too.
        with self.assertRaises(ValueError):
            candles("BTC", NOW + 5 * 3600)

    def test_short_funding_sign_and_fallback_interval(self, request):
        row = {"lastFundingRate": "0.0001", "time": NOW * 1000, "symbol": "BTCUSDT"}
        fallback = {"instId": "BTC-USDT-SWAP", "fundingRate": "-0.0001",
                    "ts": NOW * 1000, "fundingTime": 0, "nextFundingTime": 14400000}
        request.side_effect = [row, dict(row, time=0), {"data": [fallback]}]
        self.assertAlmostEqual(funding("BTC", NOW)[0], -10.95)
        self.assertAlmostEqual(funding("BTC", NOW)[0], 21.9)

    def test_scan_keeps_online_usd_coins_with_real_numbers(self, request):
        def product(base, quote="USD", disabled=False):
            return {"id": f"{base}-{quote}", "base_currency": base, "quote_currency": quote,
                    "status": "online", "trading_disabled": disabled}

        def stats(last):
            return {"stats_24hour": {"open": "10", "last": last, "volume": "60"}, "stats_30day": {"volume": "900"}}

        products = [product("AAA"), product("OFF", disabled=True), product("EUR", "EUR"), product("NEW"), product("BAD")]
        request.side_effect = [products, {"AAA-USD": stats("11"), "OFF-USD": stats("11"), "BAD-USD": stats("NaN")}]
        coins = scan()
        self.assertEqual(list(coins), ["AAA"])
        self.assertAlmostEqual(coins["AAA"]["change"], 10)
        self.assertEqual((coins["AAA"]["volume"], coins["AAA"]["surge"]), (660, 2))
        request.side_effect = OSError("down")
        with self.assertRaises(ValueError):
            scan()

    def test_stdout_without_telegram(self, request):
        with patch.dict("os.environ", {}, clear=True), redirect_stdout(io.StringIO()) as out:
            push("PAPER · example")
        self.assertEqual(out.getvalue(), "PAPER · example\n")
        request.assert_not_called()

    def test_telegram_body_and_failure(self, request):
        request.side_effect = [{"ok": True}, OSError("private")]
        with patch.dict("os.environ", TELEGRAM_BOT_TOKEN="sample", TELEGRAM_CHAT_ID="123"):
            push("PAPER · example")
            self.assertIn(b"chat_id=123&text=PAPER+", request.call_args.args[1])
            with self.assertRaisesRegex(ValueError, "^Telegram delivery unconfirmed$"):
                push("PAPER · example")
