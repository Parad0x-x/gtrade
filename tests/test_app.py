import json
import time
import unittest
from contextlib import closing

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

    def test_state_counts_checks_missed_since_the_last_answer(self):
        with closing(connect(":memory:")) as db:
            for ts, error in ((1, "down"), (2, None), (3, "down"), (4, "down")):
                db.execute("INSERT INTO calls(ts, error) VALUES (?,?)", (ts, error))
            s = state(db, DEFAULT, {})
            self.assertEqual((s["misses"], s["answered"]), (2, 2))


if __name__ == "__main__":
    unittest.main()
