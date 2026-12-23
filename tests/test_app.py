import json
import time
import unittest
from contextlib import closing
from dataclasses import replace

from hedge_desk.app import state
from hedge_desk.book import connect
from tests.test_desk import DEFAULT, NOW


class AppStateTests(unittest.TestCase):
    def test_state_decodes_marks_and_proposals(self):
        with closing(connect(":memory:")) as db:
            self.assertEqual(state(db, DEFAULT, {})["marks"], [])
            detail = {"BTC": {"price": 100, "change": 0.01, "value": 50, "beta": 1}}
            db.execute("""INSERT INTO snapshots(ts, mode, holdings, book, dd, vol, hedge_pnl, poll_s, detail)
                          VALUES (?, 'PAPER', ?, 50, 12, 40, 1.5, 300, ?)""",
                       (int(time.time()) - 60, json.dumps({"BTC": 0.5}), json.dumps(detail)))
            db.execute("""INSERT INTO proposals(ts, mode, action, reason, instrument, market, quantities,
                          prices, message, slot) VALUES (?, 'PAPER', 'OPEN', 'drawdown', 'BTC-PERP',
                          'OKX', '{"BTC": 0.1}', '{"BTC": 100}', 'm', 'open')""", (NOW,))
            db.execute("INSERT INTO snapshots(ts, mode, poll_s) VALUES (?, 'LIVE', 300)", (NOW,))
            s = state(db, DEFAULT, {"polling": False})
            # Only this mode's marks come back, with JSON columns decoded.
            self.assertEqual(len(s["marks"]), 1)
            self.assertEqual(s["marks"][0]["detail"]["BTC"]["beta"], 1)
            self.assertEqual(s["marks"][0]["holdings"], {"BTC": 0.5})
            self.assertEqual(s["proposals"][0]["quantities"], {"BTC": 0.1})
            self.assertEqual(s["settings"]["mode"], "PAPER")

    def test_apac_uses_later_mark_and_all_paper_history(self):
        settings = replace(DEFAULT, paper_fee_pct=1.2, poll_s=120)
        end = 9 * 3600
        with closing(connect(":memory:")) as db:
            self.assertEqual(state(db, settings, {})["paper"]["apac_vs_holding"], 0)
            for offset, qty, pnl in [(-120, 1, 10), (0, 1, 11), (300, 1, 13),  # Midnight and exact gap limit.
                                     (601, 1, 20), (721, 2, 30), (841, 2, 29),  # Gap, new holdings, then -1.
                                     (end - 120, 2, 40), (end - 1, 2, 44), (end, 2, 99)]:
                db.execute("""INSERT INTO snapshots(ts, mode, holdings, hedge_pnl, poll_s)
                              VALUES (?, 'PAPER', ?, ?, 120)""", (NOW + offset, json.dumps({"ETH": qty}), pnl))
            db.execute("INSERT INTO snapshots(ts, mode) VALUES (?, 'LIVE')", (NOW + 1,))
            for offset, mode in [(-1, "PAPER"), (0, "PAPER"), (100, "LIVE"), (end - 1, "PAPER"), (end, "PAPER")]:
                db.execute("INSERT INTO proposals(ts, mode, quantities) VALUES (?, ?, '{}')", (NOW + offset, mode))
            paper = state(db, settings, {})["paper"]
            self.assertEqual(paper["apac_vs_holding"], 1 + 2 - 1 + 4)
            self.assertEqual((paper["apac_trades"], paper["total"]), (2, 4))
            self.assertNotIn("paper", state(db, DEFAULT, {}))

    def test_state_counts_checks_missed_since_the_last_answer(self):
        with closing(connect(":memory:")) as db:
            for ts, error in ((1, "down"), (2, None), (3, "down"), (4, "down")):
                db.execute("INSERT INTO calls(ts, error) VALUES (?,?)", (ts, error))
            s = state(db, DEFAULT, {})
            self.assertEqual((s["misses"], s["answered"]), (2, 2))


if __name__ == "__main__":
    unittest.main()
