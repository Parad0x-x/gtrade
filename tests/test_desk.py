import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from hedge_desk.book import confirm_flat, connect, paper_ready, report
from hedge_desk.desk import authorize_live, poll
from hedge_desk.feeds import DAY
from hedge_desk.strategy import Measures, Settings, beta, drawdown, hedge_size, measure, trigger

DEFAULT = Settings("PAPER", 300, 10, 80, 0.5, "BTC-PERP", 40, 20, 4, 4)
NOW = 100 * DAY
CLOSES = [100 + (i % 2) * 0.1 for i in range(31)]


class StrategyTests(unittest.TestCase):
    def test_minimum_hold_limits(self):
        with open("settings.local.txt") as f:
            base = f.read()
        for option in ("MIN_HOLD_H nan", "MIN_HOLD_H inf", "MIN_HOLD_H -0.1", "MIN_HOLD_H 168.1",
                       "HOLD_STOP_PCT nan", "HOLD_STOP_PCT inf", "HOLD_STOP_PCT -0.1", "HOLD_STOP_PCT 50.1"):
            with self.subTest(option), patch("builtins.open", return_value=io.StringIO(base + "\n" + option)), \
                    self.assertRaises(ValueError):
                Settings.load()
        with patch("builtins.open", return_value=io.StringIO(base + "\nMIN_HOLD_H 168\nHOLD_STOP_PCT 50")):
            settings = Settings.load()
            self.assertEqual((settings.min_hold_h, settings.hold_stop_pct), (168, 50))

    def test_paper_fee_and_record_limits(self):
        with open("settings.local.txt") as f:
            base = f.read()
        for option in ("PAPER_FEE_PCT nan", "PAPER_FEE_PCT inf", "PAPER_FEE_PCT -1",
                       "PAPER_FEE_PCT 5.01", "INTRADAY -1", "INTRADAY 2", "INTRADAY 0.5",
                       "OWN_RECORD -1", "OWN_RECORD 2", "OWN_RECORD 0.5"):
            with self.subTest(option), patch("builtins.open", return_value=io.StringIO(base + "\n" + option)), \
                    self.assertRaises(ValueError):
                Settings.load()
        with patch("builtins.open", return_value=io.StringIO(base + "\nPAPER_FEE_PCT 5\nINTRADAY 1")):
            self.assertEqual(Settings.load().paper_fee_pct, 5)

    def test_beta_from_daily_returns(self):
        def prices(scale):
            result = [100]
            for r in [0.02, -0.01, 0.01] * 10:
                result.append(result[-1] * (1 + r * scale))
            return result

        self.assertAlmostEqual(beta(prices(2), prices(1)), 2)
        with self.assertRaises(ValueError):
            beta(prices(1)[:-1], prices(1))

    def test_drawdown_uses_prior_peak_and_current_price(self):
        self.assertEqual(drawdown(80, 100), 20)
        m = measure({"BTC": 2}, {"BTC": CLOSES + [90]}, prior_peak=240)
        self.assertEqual(m.dd, 25)
        self.assertEqual(m.book, 180)
        self.assertAlmostEqual(m.betas["BTC"], 1)
        self.assertLess(m.vol, 5)  # Intraday drop is not a completed return.
        self.assertAlmostEqual(m.trend30, (180 / (2 * CLOSES[1]) - 1) * 100)  # Today against 30 days ago.

    def test_strict_trigger_thresholds(self):
        m = Measures({}, {}, 10, 80)
        self.assertIsNone(trigger(m, DEFAULT))
        self.assertEqual(trigger(replace(m, dd=10.01), DEFAULT), "drawdown")
        self.assertEqual(trigger(replace(m, vol=81), DEFAULT), "volatility")

    def test_beta_sizing_and_cap(self):
        m = Measures({"BTC": 100, "ETH": 100}, {"BTC": 1, "ETH": 0.4}, 12, 40)
        self.assertEqual(hedge_size(m, DEFAULT), 70)
        self.assertEqual(hedge_size(m, replace(DEFAULT, hedge_ratio=1)), 80)
        self.assertEqual(hedge_size(replace(m, betas={"BTC": 1, "ETH": -2}), DEFAULT), 0)


class DeskTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch("hedge_desk.feeds.urlopen", side_effect=AssertionError("network")))
        self.enterContext(patch("hedge_desk.desk.portfolio", return_value={"BTC": 1}))
        self.candles = self.enterContext(patch("hedge_desk.feeds.candles"))
        self.funding = self.enterContext(patch("hedge_desk.feeds.funding", return_value=(5, "BTCUSDT")))
        self.push = self.enterContext(patch("hedge_desk.feeds.push"))

    def tick(self, price, when=NOW, **options):
        self.candles.return_value = CLOSES + [price], "test"
        poll(self.db, replace(DEFAULT, **options), "unused.csv", when)

    def last_kill(self):
        return tuple(self.db.execute("SELECT seat,reason FROM kills ORDER BY rowid DESC").fetchone())

    def test_missing_price_kills_before_measurement(self):
        self.candles.side_effect = ValueError("missing candle")
        self.tick(80)
        self.assertEqual(self.last_kill(), ("WATCHER", "no data"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM snapshots").fetchone()[0], 0)
        self.funding.assert_not_called()
        self.push.assert_not_called()

    def test_undefined_beta_kills(self):
        self.candles.side_effect = [([100] * 32, "test")]
        self.tick(80)
        self.assertEqual(self.last_kill(), ("MEASURE", "no data"))
        self.push.assert_not_called()

    def test_calm(self):
        self.tick(100)
        self.assertEqual(self.last_kill(), ("TRIGGER", "calm"))
        self.push.assert_not_called()

    def test_funding_missing_or_expensive(self):
        self.funding.side_effect = [ValueError("no rate"), (20.01, "BTCUSDT")]
        self.tick(80)
        self.assertEqual(self.last_kill(), ("RISK", "no data"))
        self.tick(80, NOW + 300)
        self.assertEqual(self.last_kill(), ("RISK", "funding too costly"))
        self.push.assert_not_called()

    def test_paper_slot_unwind_and_report(self):
        self.tick(80)
        self.assertTrue(self.push.call_args.args[0].startswith("PAPER · OPEN"))
        self.tick(70, NOW + 300)
        self.assertEqual(self.last_kill(), ("RISK", "hedge already open"))
        report(self.db, NOW + 300)
        self.assertIn("unhedged $-10.00, hedged $-6.00", self.output.getvalue())
        self.assertIn("hedge already open: 1", self.output.getvalue())
        self.tick(100, NOW + 600, hedge_instrument="ETH-PERP")
        self.assertIn("BUY reduce-only 0.4 BTC", self.push.call_args.args[0])
        self.funding.assert_called_once()
        self.tick(100, NOW + 900)
        pnl = self.db.execute("SELECT hedge_pnl FROM snapshots ORDER BY ts DESC").fetchone()[0]
        self.assertAlmostEqual(pnl, -8)
        self.tick(80, NOW + 1200, daily_max_proposals=2)
        self.assertEqual(self.last_kill(), ("RISK", "daily cap"))
        self.tick(80, NOW + DAY, daily_max_proposals=2)
        self.assertEqual(self.push.call_count, 3)

    def test_usdc_rotation_and_reverse(self):
        self.tick(80, hedge_instrument="USDC")
        self.assertIn("SELL 0.4 BTC for USDC", self.push.call_args.args[0])
        self.tick(100, NOW + 300)
        self.assertIn("BUY 0.4 BTC with USDC", self.push.call_args.args[0])
        self.funding.assert_not_called()

    def test_eth_perp_uses_eth_price_and_funding(self):
        self.candles.side_effect = [(CLOSES + [80], "test"), (CLOSES + [10], "test")]
        self.funding.return_value = (0, "ETHUSDT")
        self.tick(80, hedge_instrument="ETH-PERP")
        self.funding.assert_called_once_with("ETH", NOW)
        self.assertIn("short 3.2 ETH", self.push.call_args.args[0])

    def test_unconfirmed_push_preserves_journal_and_slot(self):
        self.push.side_effect = ValueError("unconfirmed")
        self.tick(80)
        self.assertEqual(self.last_kill(), ("PUSH", "delivery unconfirmed"))
        self.tick(80, NOW + 300)
        self.assertEqual(self.push.call_count, 1)

    def test_live_proposals_never_assume_a_fill_or_release_slot(self):
        with patch("hedge_desk.desk.paper_ready", return_value=True), \
                patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="LIVE ON"):
            self.tick(80, mode="LIVE")
        self.tick(100, NOW + 300, mode="LIVE")
        self.tick(80, NOW + 600, mode="LIVE")
        self.assertEqual(self.last_kill(), ("RISK", "awaiting flat confirmation"))
        row = self.db.execute("SELECT * FROM proposals WHERE slot IS NOT NULL").fetchone()
        self.assertEqual(json.loads(row["quantities"]), {"BTC": 0.4})
        confirm_flat(self.db, row["id"])
        self.tick(80, NOW + 900, mode="LIVE")
        self.assertEqual(self.push.call_count, 3)
        self.assertFalse(self.db.execute("SELECT 1 FROM snapshots WHERE hedge_pnl IS NOT NULL").fetchone())

    def test_full_paper_days_and_interactive_phrase(self):
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input") as phrase:
            self.tick(80, mode="LIVE")
            self.assertEqual(self.last_kill(), ("GATE", "need 72 hours of PAPER coverage"))
            self.candles.assert_not_called()
            phrase.assert_not_called()
            self.db.executemany("INSERT INTO snapshots(ts,mode,poll_s) VALUES (?,'PAPER',300)",
                                [(ts,) for ts in range(NOW - 3 * DAY, NOW + 1, 300)])
            self.assertFalse(paper_ready(self.db, NOW - 1))
            with patch("sys.stdin.isatty", return_value=False):
                self.assertFalse(authorize_live(self.db, NOW))
                phrase.assert_not_called()
            phrase.side_effect = ["live on", "LIVE ON"]
            self.assertFalse(authorize_live(self.db, NOW))
            self.assertTrue(authorize_live(self.db, NOW))
            self.db.execute("DELETE FROM snapshots WHERE ts BETWEEN ? AND ?", (NOW - DAY, NOW - DAY + 900))
            self.assertFalse(paper_ready(self.db, NOW))
