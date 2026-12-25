import hashlib
import io
import json
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from hedge_desk import grok
from hedge_desk.app import state
from hedge_desk.book import connect
from hedge_desk.desk import PRICE_WORKERS, poll
from hedge_desk.strategy import Measures, Settings
from tests.test_desk import CLOSES, DEFAULT, NOW

GROK = replace(DEFAULT, hedge_instrument="USDC", engine="grok")


def coin(price=2, change=5, volume=5e6, surge=1):
    return {"price": price, "change": change, "volume": volume, "surge": surge}


class LocalModelTests(unittest.TestCase):
    def test_constant_settings_are_local_paper_only(self):
        settings = Settings.load("settings.constant.txt")
        self.assertEqual(settings, replace(Settings.load("settings.local.txt"), grok_every_s=120, grok_picks=0,
                                           daily_max_proposals=1000, intraday=1, paper_fee_pct=1.2,
                                           drawdown_trigger_pct=5, vol_trigger_pct=50, rule_opens=1,
                                           min_hold_h=24, hold_stop_pct=2.4,
                                           allowed_coins="ETH,LINK,UNI,AAVE"))
        self.assertEqual((settings.mode, settings.grok_bot, settings.poll_s), ("PAPER", "ollama:gemma3:12b", 120))
        # Three requests per coin including BTC, scan (2) and optional notification (1).
        batches = (len(settings.allowed) + 1 + PRICE_WORKERS - 1) // PRICE_WORKERS
        self.assertLess(grok.WAIT_S + (3 * batches + 3) * 10, 2 * settings.poll_s + 60)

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

    def tick(self, when, price=100, closes=None, settings=GROK, **answer):
        def reply(bot, prompt, ticket):
            self.assertFalse(self.db.in_transaction)  # A slow answer must not lock the book.
            self.assertNotIn("\n", prompt)
            self.assertIn(f'exactly "{ticket}"', prompt)
            return "Sure:\n" + json.dumps({"ticket": ticket, "hedge_pct": 0, "reason": "because", **answer})
        self.ask.side_effect = reply
        self.candles.return_value = CLOSES + [price], "test"
        if closes:
            self.candles.side_effect = lambda symbol, now: (closes[symbol], "test")
        poll(self.db, settings, "unused.csv", when)

    def last_kill(self):
        return tuple(self.db.execute("SELECT seat,reason FROM kills ORDER BY rowid DESC").fetchone())

    def check_prompt(self, desk, digest):
        # Full prompt bytes (constant: with its 24 hour hold), including a closed trade for the constant desk.
        settings = replace(Settings.load(f"settings.{desk}.txt"), rule_opens=0)  # The model opens here.
        with patch("hedge_desk.grok.secrets.token_hex", return_value="abc123"), \
                patch("hedge_desk.desk.portfolio", return_value={"ETH": 1}):
            self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
            self.tick(NOW + 3600, 90, settings=settings, action="CLOSE")
            self.tick(NOW + 7200, settings=settings, action="HOLD")
        self.assertEqual(hashlib.sha256(self.ask.call_args.args[1].encode()).hexdigest(), digest)

    def test_local_prompt_unchanged(self):
        self.check_prompt("local", "cdfb0995332a80e77b4e3ddeea491c52e4e3fa54060a234fa976464d63f50403")

    def test_constant_prompt_unchanged(self):
        self.check_prompt("constant", "ba1b52b3cbbf81ffbd3319ced4fb328de4990139ab8c6a786b99d133f41bc9ec")

    def test_minimum_hold_refuses_bounce_until_expiry(self):
        settings = Settings.load("settings.grok.txt")
        self.tick(NOW, 1492.84, settings=settings, action="HEDGE", hedge_pct=40)
        self.assertIn("Closes before 24 hours are refused unless the hedge is in profit after fees "
                      "or the price rose 2.4% against it.", self.ask.call_args.args[1])
        self.tick(NOW + 18 * 3600, 1511.52, settings=settings, action="CLOSE")
        self.assertEqual(self.last_kill(), ("RISK", "minimum hold"))
        detail = self.db.execute("SELECT detail FROM kills").fetchone()[0]
        self.assertIn("18.00h", detail)
        self.assertIn("+1.25%", detail)
        self.assertEqual(self.db.execute("SELECT slot FROM proposals").fetchone()[0], "open")
        self.assertEqual(self.push.call_count, 1)
        self.tick(NOW + 24 * 3600, 1511.52, settings=settings, action="CLOSE")
        self.assertEqual(self.push.call_count, 2)
        self.assertAlmostEqual(self.db.execute("SELECT realized FROM proposals WHERE parent=1").fetchone()[0],
                               (1492.84 - 1511.52) * .4)

    def test_early_profit_must_exceed_both_fees(self):
        settings = Settings.load("settings.grok.txt")
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 900, 97.6, settings=settings, action="CLOSE")
        self.assertEqual(self.last_kill(), ("RISK", "minimum hold"))
        self.tick(NOW + 1800, 97.59, settings=settings, action="CLOSE")
        self.assertEqual(self.push.call_count, 2)

    def test_early_close_at_stop_only_when_requested(self):
        settings = Settings.load("settings.grok.txt")
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 900, 103, settings=settings, action="HOLD")
        self.assertEqual(self.last_kill(), ("GROK", "grok holds"))
        self.tick(NOW + 1800, 102.39, settings=settings, action="CLOSE")
        self.assertEqual(self.last_kill(), ("RISK", "minimum hold"))
        self.tick(NOW + 2700, 102.4, settings=settings, action="CLOSE")
        self.assertEqual(self.push.call_count, 2)

    def test_local_hold_uses_paper_fee_and_zero_disables_stop(self):
        settings = replace(Settings.load("settings.local.txt"), min_hold_h=12.5, paper_fee_pct=0.5)
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 900, 103, settings=settings, action="CLOSE")
        self.assertEqual(self.last_kill(), ("RISK", "minimum hold"))
        self.tick(NOW + 1800, 98.9, settings=settings, action="CLOSE")
        self.assertEqual(self.push.call_count, 2)

    def test_no_hold_or_record_by_default(self):
        self.tick(NOW, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 3600, 101, action="CLOSE")
        self.assertEqual(self.push.call_count, 2)
        prompt = self.ask.call_args.args[1]
        for text in ("Closes before", "your_record", "your_recent_trades"):
            self.assertNotIn(text, prompt)

    def test_grok_record_keeps_gross_results_and_separate_fee_estimates(self):
        settings = Settings.load("settings.grok.txt")
        self.assertEqual((settings.paper_fee_pct, settings.intraday), (0, 0))
        with patch("hedge_desk.desk.portfolio", return_value={"ETH": 1}):
            self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
            self.tick(NOW + 3600, 90, settings=settings, action="CLOSE")
            self.tick(NOW + 7200, settings=settings, action="HOLD")
        prompt = self.ask.call_args.args[1]
        facts = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]
        self.assertNotIn("since_last_mark_pct", facts["coins"]["ETH"])
        self.assertEqual(facts["your_record"], {"closed": 1, "wins": 1, "losses": 0, "total_before_fees_usd": 4})
        trade, = facts["your_recent_trades"]
        self.assertEqual(trade["result_before_fees_usd"], 4)
        self.assertEqual(trade["fees_round_trip_usd"], 0.912)
        self.assertEqual([m[0] for m in self.db.execute("SELECT hedge_pnl FROM snapshots")], [0, 4, 4])

    def test_record_without_intraday_or_hold_counts_bought_and_sold_legs(self):
        settings = replace(GROK, own_record=1)
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40, into=["AAA"])
        closes = {"BTC": CLOSES + [90], "AAA": [2] * 31 + [2.5]}
        self.tick(NOW + 3600, settings=settings, closes=closes, action="CLOSE")
        self.tick(NOW + 7200, settings=settings, action="HOLD")
        prompt = self.ask.call_args.args[1]
        self.assertNotIn("Closes before", prompt)
        facts = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]
        self.assertEqual(facts["your_recent_trades"][0]["fees_round_trip_usd"], (40 + 40 + 36 + 50) * .012)

    def test_constant_rejects_btc_before_pricing(self):
        self.tick(NOW, settings=Settings.load("settings.constant.txt"), action="HOLD")
        seat, reason = self.last_kill()
        self.assertEqual(seat, "WATCHER")
        self.assertIn("BTC", reason)
        self.candles.assert_not_called()
        self.ask.assert_not_called()

    def test_allow_list_filters_offers_and_answers_even_with_picks_enabled(self):
        settings = replace(GROK, allowed_coins="BTC,LINK")
        self.scan.return_value["LINK"] = coin()
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=20, into=["AAA"])
        prompt = self.ask.call_args.args[1]
        self.assertIn("Only BTC, LINK and USDC", prompt)
        self.assertIn('"LINK":', prompt)
        self.assertNotIn("AAA", prompt)
        self.assertEqual(self.last_kill(), ("GROK", "no answer"))
        self.assertFalse(self.db.execute("SELECT 1 FROM proposals").fetchone())
        self.assertNotIn("allowed_coins", state(self.db, GROK, {})["settings"])

    def test_constant_hedges_its_four_coins_and_requires_every_price(self):
        settings = replace(Settings.load("settings.constant.txt"), rule_opens=0)
        held = {"ETH": 0.003, "LINK": 0.2, "UNI": 0.3, "AAVE": 0.015}
        with patch("hedge_desk.desk.portfolio", return_value=held):
            self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
            legs = self.db.execute("SELECT quantities FROM proposals").fetchone()[0]
            self.assertEqual(set(json.loads(legs)), set(held))
            self.assertEqual({c.args[0] for c in self.candles.call_args_list}, set(held) | {"BTC"})
            self.assertIn("into must be []", self.ask.call_args.args[1])
            self.candles.side_effect = ValueError("UNI missing")
            self.tick(NOW + 120, settings=settings, action="CLOSE")
            self.assertEqual(self.last_kill(), ("WATCHER", "no data"))
            self.assertEqual(self.ask.call_count, 1)

    def test_rule_opens_and_the_model_only_closes(self):
        settings = replace(GROK, rule_opens=1, min_hold_h=24, paper_fee_pct=1.2)
        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
        self.assertEqual((self.last_kill(), self.ask.call_count), (("TRIGGER", "calm"), 0))
        self.tick(NOW + 3600, 80, settings=settings, action="HOLD")  # The rule flags a drawdown.
        row = self.db.execute("SELECT * FROM proposals").fetchone()
        self.assertEqual((row["action"], row["reason"], self.ask.call_count), ("OPEN", "drawdown", 0))
        self.tick(NOW + 7200, 80, settings=settings, action="CLOSE")
        self.assertEqual((self.last_kill(), self.ask.call_count), (("RISK", "minimum hold"), 1))
        self.tick(NOW + 26 * 3600, 80, settings=settings, action="CLOSE")
        self.assertEqual(self.db.execute("SELECT action FROM proposals ORDER BY id DESC").fetchone()[0], "UNWIND")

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

    def test_paper_fees_paid_and_reserved(self):
        settings = replace(GROK, paper_fee_pct=1.2)
        self.tick(NOW, action="HEDGE", hedge_pct=40, settings=settings)
        with patch("hedge_desk.app.time.time", return_value=NOW):
            view = state(self.db, settings, {})
        self.assertAlmostEqual(view["marks"][-1]["hedge_pnl"], -0.96)
        self.assertAlmostEqual(view["paper"]["fees"], 0.48)  # Only the sale has happened.
        self.tick(NOW + 3600, price=95, action="HOLD", settings=settings)
        self.assertIn('"profit_usd": 1.064', self.ask.call_args.args[1])
        self.tick(NOW + 7200, price=90, action="CLOSE", settings=settings)
        self.tick(NOW + 10800, action="HOLD", settings=settings)
        with patch("hedge_desk.app.time.time", return_value=NOW + 86400):
            view = state(self.db, settings, {})
        self.assertAlmostEqual(view["paper"]["fees"], 0.912)
        self.assertEqual((view["paper"]["today"], view["paper"]["total"]), (0, 2))
        self.assertAlmostEqual(view["proposals"][0]["realized"], 3.088)
        for mark, expected in zip(view["marks"], [-0.96, 1.064, 3.088, 3.088], strict=True):
            self.assertAlmostEqual(mark["hedge_pnl"], expected)

    def test_zero_fee_marks_unchanged(self):
        self.tick(NOW, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 3600, price=95, action="CLOSE")
        self.assertEqual([m[0] for m in self.db.execute("SELECT hedge_pnl FROM snapshots")], [0, 2])
        self.assertNotIn("paper", state(self.db, GROK, {}))

    def test_paper_stats_include_more_than_the_activity_list(self):
        settings = replace(GROK, paper_fee_pct=1, daily_max_proposals=1000, grok_every_s=300)
        for i in range(52):
            self.tick(NOW + i * 300, action="CLOSE" if i % 2 else "HEDGE", hedge_pct=10, settings=settings)
        with patch("hedge_desk.app.time.time", return_value=NOW + 52 * 300):
            view = state(self.db, settings, {})
        self.assertEqual(len(view["proposals"]), 50)
        self.assertEqual((view["paper"]["total"], view["paper"]["today"]), (52, 52))
        self.assertAlmostEqual(view["paper"]["fees"], 5.2)
        self.assertAlmostEqual(view["marks"][-1]["hedge_pnl"], -5.2)

    def test_paper_fees_count_both_sides_of_a_rotation(self):
        settings = replace(GROK, paper_fee_pct=1)
        self.tick(NOW, action="HEDGE", hedge_pct=40, into=["AAA"], settings=settings)
        closes = {"BTC": CLOSES + [90], "AAA": [2] * 31 + [2.5]}
        self.tick(NOW + 3600, action="CLOSE", closes=closes, settings=settings)
        view = state(self.db, settings, {})
        self.assertAlmostEqual(view["paper"]["fees"], (40 + 40 + 36 + 50) * .01)
        self.assertAlmostEqual(view["realized"], 14 - 1.66)

    def test_asked_hourly_or_when_the_signal_flips(self):
        self.tick(NOW, action="HOLD")
        self.tick(NOW + 300, action="HEDGE", hedge_pct=10)
        self.assertEqual(self.ask.call_count, 1)
        self.assertEqual(self.last_kill(), ("GROK", "between checks"))
        self.tick(NOW + 600, price=80, action="HOLD")
        self.assertEqual(self.ask.call_count, 2)

    def test_intraday_record_uses_closed_paper_results_after_both_fees(self):
        settings = replace(GROK, intraday=1, paper_fee_pct=1.2)

        def facts():
            prompt = self.ask.call_args.args[1]
            self.assertIn("avoid repeating losing patterns", prompt)
            return json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]

        self.tick(NOW, settings=settings, action="HEDGE", hedge_pct=40)
        empty = facts()
        self.assertEqual(empty["your_recent_trades"], [])
        self.assertEqual(empty["your_record"], {"closed": 0, "wins": 0, "losses": 0, "total_after_fees_usd": 0})
        self.tick(NOW + 3600, 90, settings=settings, action="CLOSE")
        self.assertEqual(facts()["your_record"]["closed"], 0)
        self.tick(NOW + 7200, settings=settings, action="HEDGE", hedge_pct=40)
        self.tick(NOW + 10800, 99, settings=settings, action="CLOSE")  # A small gross gain loses after fees.
        self.tick(NOW + 14400, settings=settings, action="HOLD")
        result = facts()
        self.assertEqual(result["your_record"], {"closed": 2, "wins": 1, "losses": 1, "total_after_fees_usd": 2.5328})
        last, first = result["your_recent_trades"]
        self.assertEqual(last["result_after_fees_usd"], -0.5552)
        self.assertEqual(first, {"open_utc": "1970-04-11 00:00 UTC", "open_prices": {"BTC": 100},
                                 "close_utc": "1970-04-11 01:00 UTC", "close_prices": {"BTC": 90},
                                 "hours_held": 1, "result_after_fees_usd": 3.088})

    def test_intraday_record_counts_all_but_shows_last_ten(self):
        settings = replace(GROK, intraday=1, daily_max_proposals=1000, grok_every_s=300)
        for i in range(23):
            self.tick(NOW + i * 300, 100 + i, settings=settings, action="CLOSE" if i % 2 else "HEDGE", hedge_pct=10)
        prompt = self.ask.call_args.args[1]
        facts = json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]
        self.assertEqual(facts["your_record"]["closed"], 11)
        self.assertEqual([t["open_prices"]["BTC"] for t in facts["your_recent_trades"]], list(range(120, 100, -2)))

    def test_intraday_uses_only_available_prior_marks(self):
        settings = replace(GROK, poll_s=120, grok_every_s=120, intraday=1, paper_fee_pct=1.2)

        def ask(ts, price):
            self.tick(ts, price, settings=settings, action="HOLD")
            prompt = self.ask.call_args.args[1]
            self.assertIn("1.2% each way", prompt)
            self.assertIn("round trip", prompt)
            return json.JSONDecoder().raw_decode(prompt[prompt.index("{"):])[0]["coins"]["BTC"]

        first = ask(NOW, 100)
        self.assertNotIn("since_last_mark_pct", first)
        partial = ask(NOW + 120, 105)
        self.assertEqual(partial["since_last_mark_pct"], 5)
        self.assertNotIn("change_15m_pct", partial)
        self.assertNotIn("change_1h_pct", partial)
        ask(NOW + 3600 - 960, 80)
        ask(NOW + 3600 - 120, 120)
        last = ask(NOW + 3600, 90)
        self.assertEqual(last["since_last_mark_pct"], -25)
        self.assertEqual(last["change_15m_pct"], 12.5)
        self.assertEqual(last["change_1h_pct"], -10)
        self.assertNotIn("change_15m_pct", ask(NOW + 7200, 91))

    def test_intraday_makes_a_flagged_rule_the_default(self):
        settings = replace(GROK, intraday=1, paper_fee_pct=1.2)
        def ask(dd, slot=None):
            return grok.question(settings, Measures({"BTC": 100}, {"BTC": 1}, dd, 1), {"BTC": 100}, {"BTC": 0},
                                 slot, 0, {"scanned": 1, "up": 0}, {}, "t")
        self.assertIn("HEDGE is the default", ask(settings.drawdown_trigger_pct + 1))
        self.assertNotIn("HEDGE is the default", ask(0))
        slot = {"quantities": "{}", "prices": "{}"}
        self.assertNotIn("HEDGE is the default", ask(settings.drawdown_trigger_pct + 1, slot))
        self.assertNotIn("HEDGE is the default", grok.question(
            GROK, Measures({"BTC": 100}, {"BTC": 1}, GROK.drawdown_trigger_pct + 1, 1), {"BTC": 100}, {"BTC": 0},
            None, 0, {"scanned": 1, "up": 0}, {}, "t"))

    def test_intraday_off_preserves_the_prompt(self):
        prompt = grok.question(GROK, Measures({"BTC": 100}, {"BTC": 1}, 0, 1), {"BTC": 100}, {"BTC": 0},
                               None, 0, {"scanned": 1, "up": 0}, {}, "t")
        self.assertEqual(prompt, (
            "HEDGE DESK CHECK. This is a paper simulation. Do not place, prepare or approve any trade, and do not touch any "
            "wallet or account. You decide whether my spot crypto should be hedged right now. Use these live numbers, "
            'and read public news or X if it helps: {"coins": {"BTC": {"price_usd": 100, "today_pct": 0, "value_usd": 100, '
            '"beta_to_btc": 1}}, "book_usd": 100, "below_30d_peak_pct": 0, "volatility_7d_annual_pct": 1, '
            '"simple_rule_says": "calm", "open_hedge": null, "market": {"coins_scanned": 1, "coins_up_today": 0, '
            '"shortlist": {}}, "max_hedge_pct": 40} '
            "Choose HEDGE to open a hedge (only if open_hedge is null), CLOSE to end the open one, or HOLD to change nothing. "
            "A hedge sells hedge_pct of the book from my coins into USDC, and closing it buys them back; each way costs about 1 "
            "percent in fees. into says where that money goes: [] keeps it in USDC, the only choice that really lowers risk, "
            "or name up to 3 symbols from market.shortlist, split equally, if you expect them to beat my coins after costs. "
            "In legs, positive amounts were sold and negative were bought. hedge_pct is above 0 and at most max_hedge_pct; "
            'use 0 for HOLD and CLOSE. Reply with one JSON object and nothing else, with these keys: ticket (exactly "t"), '
            "action, hedge_pct, into, reason (one plain sentence under 160 characters)."))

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
