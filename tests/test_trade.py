import json
import shutil
import subprocess
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

from hedge_desk import trade
from hedge_desk.connect import SIGNER

ME = "account"
PRICES = {"BTC": 100.0, "ETH": 10.0}
SLOT = {"id": 7, "quantities": {"BTC": 0.4, "ETH": 4.0, "SOL": -1.0}}


class Coinbase:
    """Stand-in exchange: fills every order at the market price with a 1% fee."""

    def __init__(self):
        self.prices, self.sent, self.real, self.mode, self.usdc = dict(PRICES), [], {}, "ok", Decimal(0)

    def product(self, url):
        name = url.rsplit("/", 1)[1]
        return {"product_id": name, "status": "online", "price": str(self.prices[name[:-5]]), "price_increment": "0.01",
                "base_increment": "0.00000001", "base_min_size": "0.00000001"} | dict.fromkeys(
                ("trading_disabled", "is_disabled", "cancel_only", "post_only", "view_only"), False)

    def call(self, key, method, path, query="", body=None, refused=False):
        if method == "POST":
            size = Decimal(body["order_configuration"]["sor_limit_ioc"]["base_size"])
            value = size * Decimal(str(self.prices[body["product_id"][:-5]]))
            buy = body["side"] == "BUY"
            if path == "/orders/preview":
                # Like Coinbase: a buy whose most it can cost (limit price plus fee) is over the USDC there is refused.
                short = buy and size * Decimal(body["order_configuration"]["sor_limit_ioc"]["limit_price"]) * Decimal("1.01") > self.usdc
                return {"errs": ["PREVIEW_INSUFFICIENT_FUND"] if short else [], "commission_total": str(value / 100), "order_total": str(value)}
            self.usdc += -value * Decimal("1.01") if buy else value * Decimal("0.99")
            self.sent.append(body)
            order_id = f"o{len(self.sent)}"
            if self.mode == "refuse":
                return {"success": False, "error_response": {"message": "no funds"}}
            if self.mode != "lost":
                self.real[order_id] = {"order_id": order_id, "client_order_id": body["client_order_id"], "status": "FILLED",
                                       "filled_size": str(size), "filled_value": str(value), "total_fees": str(value / 100)}
            if self.mode != "ok":
                raise ValueError("Could not reach Coinbase")
            return {"success": True, "success_response": {"order_id": order_id}}
        if path.endswith("batch"):
            return {"orders": list(self.real.values()), "has_next": False}
        return {"order": self.real[path.rsplit("/", 1)[1]]}


class TradeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.cb = Coinbase()
        self.enterContext(patch("hedge_desk.trade.call", side_effect=self.cb.call))
        self.enterContext(patch("hedge_desk.trade.feeds.request", side_effect=self.cb.product))
        self.t = trade.Trader(Path(folder.name) / "trades.db")

    def open(self):
        ticket = self.t.prepare({}, ME, "OPEN", SLOT, self.cb.prices)
        self.t.approve({}, ME, ticket["id"], 7)
        return ticket

    def close(self):
        self.t.approve({}, ME, self.t.prepare({}, ME, "CLOSE")["id"], None)

    def test_review_sends_nothing_and_stays_under_the_cap(self):
        ticket = self.t.prepare({}, ME, "OPEN", SLOT, PRICES)
        self.assertEqual(self.cb.sent, [])
        self.assertEqual([(o["side"], o["symbol"]) for o in ticket["orders"]], [("SELL", "BTC"), ("SELL", "ETH")])
        self.assertAlmostEqual(sum(o["value"] for o in ticket["orders"]), 9.9, places=4)

    def test_ticket_works_once_unexpired_and_for_its_own_hedge(self):
        ticket = self.t.prepare({}, ME, "OPEN", SLOT, PRICES)
        for wrong in (("other", 7), (ticket["id"], 8)):
            with self.assertRaises(ValueError):
                self.t.approve({}, ME, *wrong)
            ticket = self.t.prepare({}, ME, "OPEN", SLOT, PRICES)
        with patch("hedge_desk.trade.time.time", return_value=time.time() + 121), self.assertRaisesRegex(ValueError, "expired"):
            self.t.approve({}, ME, ticket["id"], 7)
        self.assertEqual(self.cb.sent, [])
        ticket = self.open()
        with self.assertRaises(ValueError):
            self.t.approve({}, ME, ticket["id"], 7)
        self.assertEqual(len(self.cb.sent), 2)

    def test_round_trip_spends_only_what_the_sale_brought_in(self):
        self.open()
        info = self.t.summary(ME, PRICES)
        self.assertAlmostEqual(sum(info["open"].values()), 9.9 * 0.99, places=4)
        self.assertAlmostEqual(self.t.sold({}, ME)["ETH"], 0.495, places=6)
        with self.assertRaisesRegex(ValueError, "already open"):
            self.open()
        self.close()
        info = self.t.summary(ME, PRICES)
        self.assertEqual((info["open"], info["trades_today"], self.t.sold({}, ME)), ({}, 2, {}))
        self.assertTrue(all(cash >= 0 for cash, _ in self.t.books(ME).values()))
        self.assertTrue(-0.4 < info["pnl"] < -0.1)

    def test_buy_back_fits_the_sale_with_no_spare_usdc(self):
        ticket = self.t.prepare({}, ME, "OPEN", {"id": 7, "quantities": {"BTC": 0.05}}, self.cb.prices)
        self.t.approve({}, ME, ticket["id"], 7)
        self.close()  # Coinbase refuses a buy it cannot pay for, so this fails if the fee was not left room.
        self.assertEqual(self.t.summary(ME, PRICES)["open"], {})
        self.assertGreaterEqual(self.cb.usdc, 0)

    def test_daily_limit_keeps_the_last_trade_for_closing(self):
        for _ in range(2):
            self.open()
            self.close()
        with self.assertRaisesRegex(ValueError, "Daily"):
            self.open()

    def test_loss_limit_blocks_opening_but_not_closing(self):
        self.open()
        self.cb.prices = {"BTC": 130.0, "ETH": 13.0}
        self.close()
        self.assertLess(self.t.summary(ME, self.cb.prices)["pnl"], -2)
        with self.assertRaisesRegex(ValueError, "loss limit"):
            self.open()
        with self.assertRaisesRegex(ValueError, "No price"):
            self.t.prepare({}, ME, "OPEN", SLOT, {"BTC": 100})

    def test_lost_answer_is_looked_up_never_resent(self):
        self.cb.mode = "filled but lost"
        with self.assertRaisesRegex(ValueError, "may have filled"):
            self.open()
        self.assertEqual(self.t.summary(ME, PRICES)["unresolved"], 1)
        self.cb.mode = "ok"
        self.assertAlmostEqual(self.t.sold({}, ME)["BTC"], 0.0495, places=6)
        self.assertEqual(len(self.cb.sent), 1)

    def test_order_that_never_arrived_blocks_until_it_cannot_arrive(self):
        self.cb.mode = "lost"
        with self.assertRaises(ValueError):
            self.open()
        with self.assertRaisesRegex(ValueError, "still being confirmed"):
            self.t.sold({}, ME)
        with patch("hedge_desk.trade.time.time", return_value=time.time() + 200), self.assertRaisesRegex(ValueError, "still being confirmed"):
            self.t.sold({}, ME)  # Coinbase may still be listing it.
        with patch("hedge_desk.trade.time.time", return_value=time.time() + 601):
            self.assertEqual(self.t.sold({}, ME), {})

    def follow(self, slot, closed=False, commit=lambda kind: None):
        return self.t.follow({}, ME, slot, closed, self.cb.prices, commit)

    def test_automatic_mode_copies_a_fresh_hedge_once_and_buys_back(self):
        fresh, kinds = SLOT | {"ts": time.time(), "copied": False}, []
        self.assertIsNone(self.follow(None))
        self.assertIsNone(self.follow(fresh | {"ts": time.time() - 1000}))
        self.assertIsNone(self.follow(fresh | {"copied": True}))
        self.assertEqual(self.cb.sent, [])
        self.assertEqual(self.follow(fresh, commit=kinds.append), "OPEN")
        self.assertIsNone(self.follow(fresh | {"copied": True}))
        self.assertEqual(self.follow(None, closed=True, commit=kinds.append), "CLOSE")
        self.assertIsNone(self.follow(None, closed=True))
        self.assertEqual((kinds, len(self.cb.sent)), (["OPEN", "CLOSE"], 4))

    def test_automatic_mode_sends_nothing_when_paused_late_or_out_of_trades(self):
        def paused(kind):
            raise ValueError("paused")

        fresh = SLOT | {"ts": time.time(), "copied": False}
        with self.assertRaisesRegex(ValueError, "paused"):
            self.follow(fresh, commit=paused)
        self.assertEqual(self.cb.sent, [])
        self.open()
        with patch("hedge_desk.trade.MAX_TRADES", 1), self.assertRaisesRegex(ValueError, "used up"):
            self.follow(None, closed=True)
        self.assertEqual(len(self.cb.sent), 2)

    def test_refused_order_stops_the_rest(self):
        self.cb.mode = "refuse"
        with self.assertRaisesRegex(ValueError, "no funds"):
            self.open()
        self.assertEqual((len(self.cb.sent), self.t.summary(ME, PRICES)["open"]), (1, {}))


@unittest.skipUnless(shutil.which("node"), "Node.js")
class SignerLimitTests(unittest.TestCase):
    def test_signer_refuses_everything_outside_its_list(self):
        def order(product="BTC-USDC", size="0.1", config="sor_limit_ioc"):
            return {"product_id": product, "side": "SELL", "order_configuration": {config: {"base_size": size, "limit_price": "100"}}}

        def run(method, path, body=None, query=""):
            ask = {"name": "k", "privateKey": "bad", "method": method, "path": path, "query": query} | ({"body": body} if body else {})
            return subprocess.run(["node", str(SIGNER)], input=json.dumps(ask), capture_output=True, encoding="utf-8", timeout=20)

        # A bad key answers status 0 without any network call, which proves the request passed the list.
        self.assertEqual(json.loads(run("POST", "/orders", order()).stdout)["status"], 0)
        self.assertEqual(json.loads(run("GET", "/accounts", query="?limit=250&cursor=abc-123").stdout)["status"], 0)  # Balances page through.
        self.assertEqual(json.loads(run("GET", "/orders/historical/batch", query="?product_ids=BTC-USDC&limit=250").stdout)["status"], 0)
        for bad in (("POST", "/orders", order() | {"retail_portfolio_id": "other"}), ("GET", "/key_permissions", None, "?x=1"),
                    ("GET", "/orders/historical/batch", None, "/../../transfers"), ("POST", "/transfers"), ("POST", "/portfolios/move_funds"), ("GET", "/orders/historical/../x"),
                    ("POST", "/orders", order(size="1")), ("POST", "/orders", order("BTC-USD")), ("POST", "/orders", order(size="NaN")),
                    ("POST", "/orders", order(config="market_market_ioc"))):
            with self.subTest(bad):
                self.assertNotEqual(run(*bad).returncode, 0)


if __name__ == "__main__":
    unittest.main()
