import io
import math
import tempfile
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hedge_desk import coach, grok
from hedge_desk.__main__ import main
from hedge_desk.book import connect
from hedge_desk.feeds import DAY
from hedge_desk.strategy import Settings
from tests.test_grok import GROK

NOW = 20000 * DAY
SIZE = GROK.max_hedge_pct / 100


def prices(n, step=0.001):
    return {i * DAY: 100 * (1 + step) ** i * (1 + 0.01 * (i % 2)) for i in range(n)}


def metrics(dd=20, vol=50, trend=-10, book=100):
    return SimpleNamespace(dd=dd, vol=vol, trend=trend, trend30=0, book=book)


class CoachTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.enterContext(patch("hedge_desk.coach.MODEL", Path(folder.name) / "coach.json"))
        self.path = Path(folder.name) / "book.db"

    def test_model_is_kept_beside_the_book(self):
        with patch("sys.argv", ["hedge_desk", "report", "--db", str(self.path)]), redirect_stdout(io.StringIO()):
            self.assertEqual(main(), 0)
        self.assertEqual(coach.MODEL, self.path.with_name("coach.json"))

    def test_reward_is_growth_against_no_hedge_after_fees(self):
        self.assertEqual(coach.reward(0.1, 0, 0, SIZE), 0)
        self.assertAlmostEqual(coach.reward(-0.1, 1, 1, 0.4), math.log(0.94 / 0.9))
        self.assertAlmostEqual(coach.reward(0, 0, 1, 0.4), math.log(1 - 0.012 * 0.4))
        self.assertLess(coach.reward(0.1, 1, 1, 0.4), 0)

    def test_learns_to_hedge_falls_and_not_rises(self):
        model = coach.learn([("down", -0.02, "down"), ("up", 0.02, "up")] * 300 + [("rare", -0.5, "up")], SIZE)
        self.assertEqual([coach.choose(model, s, held) for s in ("down", "up") for held in (0, 1)], [1, 1, 0, 0])
        # One scary day, or a situation never seen, is not evidence: stay hedged.
        self.assertEqual([coach.choose(model, s, held) for s in ("rare", "new") for held in (0, 1)], [1, 1, 1, 1])
        # A tiny edge for no hedge is not enough to drop it.
        model["q"]["up"] = [[coach.EDGE / 2, 0.0], [coach.EDGE / 2, 0.0]]
        self.assertEqual([coach.choose(model, "up", held) for held in (0, 1)], [1, 1])

    def test_situation_adds_month_trend_and_breadth(self):
        self.assertEqual(coach.bucket(20, 50, -10, -20, 0.1), "21000")
        self.assertEqual(coach.bucket(0, 0, 10, 20, 0.9), "00222")
        self.assertEqual(coach.bucket(0, 0, 0), "0011x")
        closes = {c: {d * DAY: 100 + (d if c != "C" else -d) for d in range(10)} for c in "ABC"}
        wide = coach.breadth(closes)
        self.assertEqual(min(wide), 7 * DAY)
        self.assertAlmostEqual(wide[9 * DAY], 2 / 3)
        self.assertEqual(coach.breadth({"A": closes["A"]}), {})  # One coin is not breadth.

    def test_an_older_model_is_ignored(self):
        coach.MODEL.write_text('{"ts": 1, "version": 1}')
        self.assertIsNone(coach.load())

    def test_a_day_never_sees_later_prices_and_gaps_are_skipped(self):
        full = prices(80)
        early = {d: p for d, p in full.items() if d <= 50 * DAY}
        self.assertEqual(coach.days(early), [r for r in coach.days(full) if r[0] < 50 * DAY])
        changed = full | {60 * DAY: 1}
        self.assertEqual([r for r in coach.days(changed) if r[0] < 59 * DAY], [r for r in coach.days(full) if r[0] < 59 * DAY])
        del full[60 * DAY]
        self.assertFalse([r for r in coach.days(full) if 59 * DAY <= r[0] <= 80 * DAY])

    def test_exam_learns_only_from_earlier_years(self):
        history, real, seen = {"BTC": coach.days(prices(6 * 365 + 40))}, coach.learn, []
        with patch("hedge_desk.coach.learn", side_effect=lambda moves, size: seen.append(len(moves)) or real(moves, size)):
            tests = coach.exam(history, GROK, SIZE)
        self.assertEqual(len(tests), 5)
        end = len(history["BTC"]) - 1
        self.assertEqual(seen, [end - back * 365 - 2 for back in range(5, 0, -1)])

    def test_must_beat_no_hedge_rules_and_always_hedging(self):
        def year(mine, rules=0, always=0):
            return {"coach": mine, "rules": rules, "always": always}
        self.assertTrue(coach.passed([year(5), year(5), year(-1)]))
        self.assertFalse(coach.passed([year(5, always=6)] * 3))
        self.assertFalse(coach.passed([year(5, always=4.5)] * 3))  # Half a point a year over always hedging is a tie.
        self.assertTrue(coach.passed([year(5, always=3.5)] * 3))
        self.assertFalse(coach.passed([year(5, rules=6)] * 3))
        self.assertFalse(coach.passed([year(50), year(-1), year(-1)]))

    def test_constant_coach_uses_only_its_list_and_ignores_an_old_shared_model(self):
        settings = Settings.load("settings.constant.txt")
        coach.MODEL.write_text('{"ts": 1}')
        self.assertIsNone(coach.load(settings))
        page = [[t, 0, 0, 0, p] for t, p in prices(6 * 365 + 40).items()]
        with patch("hedge_desk.coach.feeds.request", side_effect=[page, []] * 4) as request, \
                patch("hedge_desk.coach.time.sleep"):
            model = coach.train(":memory:", settings, NOW)
        self.assertEqual(model["coins"], 4)
        self.assertEqual([c.args[0].split("/products/")[1].split("-")[0] for c in request.call_args_list[::2]],
                         ["ETH", "LINK", "UNI", "AAVE"])
        self.assertEqual(coach.load(settings)["ts"], NOW)
        self.assertEqual(coach.COINS, ("BTC", "ETH", "SOL", "LTC", "ADA", "LINK", "DOGE", "AVAX", "XRP", "BCH"))

    def test_trains_advises_and_tells_grok_its_record(self):
        with closing(connect(self.path)) as db:
            self.assertIsNone(coach.advise(db, GROK, metrics(), {"BTC": 1}, False, 0, NOW - 2 * DAY))  # No model yet.
            coach.advise(db, GROK, metrics(book=90), {"BTC": 1}, False, 1, NOW - DAY)
            rows = {i * DAY: p for i, p in enumerate(prices(6 * 365 + 40, -0.002).values())}
            with patch("hedge_desk.coach.COINS", ("BTC",)), patch("hedge_desk.coach.time.sleep"), \
                    patch("hedge_desk.coach.feeds.request", side_effect=[[[t, 0, 0, 0, p] for t, p in rows.items()], []]):
                model = coach.train(self.path, GROK, NOW)
            self.assertEqual(model["own_days"], 1)
            advice = coach.advise(db, GROK, metrics(), {"BTC": 1}, False, 1, NOW)
            self.assertIn(advice["suggests"], ("HOLD", "HEDGE"))
            self.assertEqual(advice["live_days"], 0)  # It had no advice to score on those days.
            self.assertIsNone(coach.advise(db, GROK, metrics(), {"BTC": 1}, False, 1, NOW + 8 * DAY))  # Too old.
            self.assertEqual(coach.summary(db, coach.load())["tests"], model["tests"])
        measured = SimpleNamespace(dd=20, vol=50, trend=-10, book=100, values={}, betas={})
        market = {"scanned": 1, "up": 1}
        text = grok.question(GROK, measured, {}, {}, None, None, market, {}, "abc", advice)
        self.assertIn('"passed_tests"', text)
        self.assertIn("You still decide", text)
        self.assertNotIn("coach", grok.question(GROK, measured, {}, {}, None, None, market, {}, "abc"))


if __name__ == "__main__":
    unittest.main()
