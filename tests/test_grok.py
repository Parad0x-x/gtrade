import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hedge_desk import grok
from hedge_desk.book import connect
from hedge_desk.desk import poll
from hedge_desk.strategy import Settings
from tests.test_desk import CLOSES, DEFAULT, NOW

GROK = replace(DEFAULT, hedge_instrument="USDC", engine="grok")


def coin(price=2, change=5, volume=5e6, surge=1):
    return {"price": price, "change": change, "volume": volume, "surge": surge}


class LocalModelTests(unittest.TestCase):
    def test_local_model_is_asked_on_this_pc_and_its_answer_is_checked(self):
        with patch("hedge_desk.grok.urlopen", return_value=io.BytesIO(json.dumps({"response": '{"ticket": "t", "action": "HOLD", "reason": "calm"}'}).encode())) as web, \
                patch("hedge_desk.grok.bridge") as bridge:
            self.assertEqual(grok.parse(grok.ask("ollama:m:1", "q", "t"), "t").action, "HOLD")
        sent = web.call_args[0][0]
        self.assertEqual((sent.host, json.loads(sent.data)["model"]), ("127.0.0.1:11434", "m:1"))
        bridge.assert_not_called()
        with patch("hedge_desk.grok.urlopen", side_effect=OSError), self.assertRaisesRegex(ValueError, "Ollama"):
            grok.ask("ollama:m:1", "q", "t")


class GrokTests(unittest.TestCase):
    def setUp(self):
        self.db = connect(":memory:")
        self.addCleanup(self.db.close)
        self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch("hedge_desk.desk.portfolio", return_value={"BTC": 1}))
        self.candles = self.enterContext(patch("hedge_desk.feeds.candles"))
        self.scan = self.enterContext(patch("hedge_desk.feeds.scan", return_value={"AAA": coin(), "BTC": coin(), "DUST": coin(volume=10)}))
        self.push = self.enterContext(patch("hedge_desk.feeds.push"))
        self.ask = self.enterContext(patch("hedge_desk.grok.ask"))
        self.enterContext(patch("hedge_desk.coach.load", return_value=None))  # Never the real trained file.

    def tick(self, when, price=100, closes=None, **answer):
        def reply(bot, prompt, ticket):
            self.assertFalse(self.db.in_transaction)  # A slow answer must not lock the book.
            self.assertNotIn("\n", prompt)
            self.assertIn(f'exactly "{ticket}"', prompt)
            return "Sure:\n" + json.dumps({"ticket": ticket, "hedge_pct": 0, "reason": "because", **answer})
        self.ask.side_effect = reply
        self.candles.return_value = CLOSES + [price], "test"
        if closes:
            self.candles.side_effect = lambda symbol, now: (closes[symbol], "test")
        poll(self.db, GROK, "unused.csv", when)

    def last_kill(self):
        return tuple(self.db.execute("SELECT seat,reason FROM kills ORDER BY rowid DESC").fetchone())

    def test_grok_opens_capped_and_closes(self):
        self.tick(NOW, action="HEDGE", hedge_pct=95)  # No rule trigger at this price: the call is Grok's.
        row = self.db.execute("SELECT * FROM proposals").fetchone()
        self.assertAlmostEqual(json.loads(row["quantities"])["BTC"], 0.4)  # MAX_HEDGE_PCT still binds.
        self.assertIn("Grok: because", row["message"])
        self.tick(NOW + 3600, action="HEDGE", hedge_pct=10)
        self.assertEqual(self.last_kill(), ("GROK", "grok holds"))  # Never a second hedge.
        self.tick(NOW + 7200, price=95, action="CLOSE")
        last = self.db.execute("SELECT * FROM proposals ORDER BY id DESC").fetchone()
        self.assertEqual(last["action"], "UNWIND")
        self.assertAlmostEqual(last["realized"], 2)

    def test_asked_hourly_or_when_the_signal_flips(self):
        self.tick(NOW, action="HOLD")
        self.tick(NOW + 300, action="HEDGE", hedge_pct=10)
        self.assertEqual(self.ask.call_count, 1)
        self.assertEqual(self.last_kill(), ("GROK", "between checks"))
        self.tick(NOW + 600, price=80, action="HOLD")
        self.assertEqual(self.ask.call_count, 2)

    def test_no_answer_changes_nothing(self):
        self.candles.return_value = CLOSES + [80], "test"  # The rule would hedge here.
        self.ask.side_effect = ValueError("app closed")
        poll(self.db, GROK, "unused.csv", NOW)
        self.assertEqual(self.last_kill(), ("GROK", "no answer"))
        self.assertEqual(self.db.execute("SELECT count(*) FROM proposals").fetchone()[0], 0)
        poll(self.db, GROK, "unused.csv", NOW + 120)
        self.assertEqual(self.ask.call_count, 1)
        poll(self.db, GROK, "unused.csv", NOW + 300)
        self.assertEqual(self.ask.call_count, 2)

    def test_longest_answer_leaves_no_gap_in_the_72_hours(self):
        # The next poll starts as soon as a slow answer ends; 2 polls + 60s is the gap paper_coverage allows.
        self.assertLess(grok.WAIT_S + 60 + 30, 2 * Settings.load("settings.grok.txt").poll_s + 60)

    def test_rotation_into_scanned_coin_and_back(self):
        self.tick(NOW, action="HEDGE", hedge_pct=40, into=["AAA"])
        row = self.db.execute("SELECT * FROM proposals").fetchone()
        legs = json.loads(row["quantities"])
        self.assertAlmostEqual(legs["BTC"], 0.4)
        self.assertAlmostEqual(legs["AAA"], -20)  # $40 at $2.
        self.assertIn("SELL 0.4 BTC for USDC, then BUY 20 AAA with it", row["message"])
        self.assertIn("(~$40.00)", row["message"])
        closes = {"BTC": CLOSES + [90], "AAA": [2] * 31 + [2.5]}
        self.tick(NOW + 3600, action="CLOSE", closes=closes)
        last = self.db.execute("SELECT * FROM proposals ORDER BY id DESC").fetchone()
        self.assertAlmostEqual(last["realized"], 0.4 * 10 + 20 * 0.5)  # Avoided BTC loss plus the AAA gain.
        self.assertIn("SELL 20 AAA for USDC, then BUY 0.4 BTC with USDC", last["message"])

    def test_shortlist_skips_held_thin_and_pegged_coins(self):
        coins = {"AAA": coin(), "BTC": coin(), "DUST": coin(volume=10), "USDX": coin(price=1, change=0.01)}
        self.assertEqual(grok.shortlist(coins, {"BTC": 1})[0], 1)
        self.assertEqual(list(grok.shortlist(coins, {"BTC": 1})[1]), ["AAA"])

    def test_failed_scan_stops_the_poll(self):
        self.scan.side_effect = ValueError("down")
        self.tick(NOW, action="HEDGE", hedge_pct=10)
        self.assertEqual(self.last_kill(), ("WATCHER", "no data"))
        self.ask.assert_not_called()

    def test_daily_cap_still_binds(self):
        for i in range(6):
            self.tick(NOW + i * 3600, action="CLOSE" if i % 2 else "HEDGE", hedge_pct=20)
        self.assertEqual(self.db.execute("SELECT count(*) FROM proposals").fetchone()[0], 4)
        caps = self.db.execute("SELECT count(*) FROM kills WHERE seat='RISK' AND reason='daily cap'").fetchone()[0]
        self.assertEqual(caps, 1)

    def test_bad_answers_are_refused(self):
        good = {"ticket": "t", "action": "HEDGE", "hedge_pct": 10, "reason": "x"}
        self.assertEqual(grok.parse(json.dumps(good), "t").hedge_pct, 10)
        for bad in ({"ticket": "old"}, {"action": "BUY"}, {"hedge_pct": 0}, {"hedge_pct": True},
                    {"hedge_pct": "10"}, {"hedge_pct": float("nan")}, {"reason": ""},
                    {"into": ["NOPE"]}, {"into": "AAA"}, {"into": ["AAA", "AAA"]}, {"into": [{}]}):
            with self.subTest(bad), self.assertRaises(ValueError):
                grok.parse(json.dumps({**good, **bad}), "t", {"AAA": {}})
        with self.assertRaises(ValueError):
            grok.parse("I would hedge 10 percent", "t")

    def test_settings_file_is_paper_only(self):
        self.assertEqual(Settings.load("settings.grok.txt").engine, "grok")
        self.assertEqual(Settings.load("settings.small.txt").engine, "rules")
        live = Path("settings.grok.txt").read_text(encoding="utf-8").replace("MODE PAPER", "MODE LIVE")
        with patch("builtins.open", return_value=io.StringIO(live)), self.assertRaisesRegex(ValueError, "PAPER only"):
            Settings.load("x")


if __name__ == "__main__":
    unittest.main()
