import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hedge_desk import app, connect
from hedge_desk.strategy import Settings
from tests.test_desk import DEFAULT

KEY = json.dumps({"name": "organizations/o/apiKeys/k", "privateKey": "-----BEGIN EC PRIVATE KEY-----\nSECRET\n-----END"})
REAL_DPAPI = connect._dpapi
ACCOUNT = "11111111-2222-3333-4444-555555555555"
VIEW = {"portfolio_uuid": ACCOUNT, "can_view": True, "can_trade": False, "can_transfer": False}


def account(symbol, value, hold="0"):
    return {"currency": symbol, "available_balance": {"value": value}, "hold": {"value": hold}}


class ConnectTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "connections.json"
        self.can, self.accounts = dict(VIEW), [account("BTC", "0.1", "0.1"), account("USD", "50"), account("DUST", "1")]
        self.enterContext(patch("hedge_desk.connect.call", side_effect=lambda key, method, path, query="":
                                self.can if path.endswith("permissions") else {"accounts": self.accounts, "has_next": False}))
        coins = {"BTC": {"price": 100}, "DUST": {"price": 0.01}, "YOUNG": {"price": 100}}
        self.enterContext(patch("hedge_desk.feeds.scan", return_value=coins))
        self.candles = self.enterContext(patch("hedge_desk.feeds.candles"))
        # Reversed bytes stand in for Windows encryption so the test runs anywhere.
        self.enterContext(patch("hedge_desk.connect._dpapi", side_effect=lambda name, data: data[::-1]))

    def test_key_that_can_trade_or_transfer_is_refused_and_not_saved(self):
        for change in ({"can_trade": True}, {"can_transfer": True}, {"can_trade": None}, {"can_view": False}):
            with self.subTest(change):
                self.can = {**VIEW, **change}
                with self.assertRaises(ValueError):
                    connect.Connections(self.path).connect_coinbase(KEY)
                self.assertFalse(self.path.exists())

    def test_trading_key_needs_trade_never_transfer_and_the_same_account(self):
        links = connect.Connections(self.path)
        links.connect_coinbase(KEY)
        for change in ({}, {"can_trade": True, "can_transfer": True}, {"can_trade": True, "can_transfer": None},
                       {"can_trade": True, "portfolio_uuid": ACCOUNT.replace("1", "9")}):
            with self.subTest(change):
                self.can = {**VIEW, **change}
                with self.assertRaises(ValueError):
                    links.connect_coinbase(KEY, trading=True)
                self.assertFalse(links.public(DEFAULT)["trading"])
        self.can = {**VIEW, "can_trade": True}
        links.connect_coinbase(KEY, trading=True)
        self.assertTrue(links.public(DEFAULT)["trading"])
        self.assertFalse(links.public(DEFAULT)["auto"], "trading must start with the user approving each trade")
        # Coins out on a hedge still count as held.
        self.assertEqual(links.holdings(lambda key, account: {"BTC": 0.3}), {"BTC": 0.5})
        self.can["can_transfer"] = True
        with self.assertRaisesRegex(ValueError, "move money"):
            links.key()

    def test_permissions_are_checked_again_on_every_read(self):
        links = connect.Connections(self.path)
        links.connect_coinbase(KEY)
        self.can["can_trade"] = True
        with self.assertRaisesRegex(ValueError, "can trade"):
            links.holdings()

    def test_holdings_add_holds_and_skip_cash_dust_and_young_coins(self):
        links = connect.Connections(self.path)
        self.candles.side_effect = lambda symbol, now: (_ for _ in ()).throw(ValueError()) if symbol == "YOUNG" else None
        self.accounts.append(account("YOUNG", "1"))
        links.connect_coinbase(KEY)
        self.assertEqual(links.holdings(), {"BTC": 0.2})
        self.assertEqual(links.skipped, ["DUST", "YOUNG"])

    def test_key_survives_restart_encrypted_and_is_never_public(self):
        connect.Connections(self.path).connect_coinbase(KEY)
        self.assertNotIn("SECRET", self.path.read_text())
        links = connect.Connections(self.path)
        self.assertEqual(links.holdings(), {"BTC": 0.2})
        self.assertEqual(links.public(DEFAULT), {"coinbase": True, "skipped": ["DUST"], "trading": False, "auto": False, "grok_bot": None})

    def test_bad_key_files(self):
        for text in (None, "", "[]", "{}", '{"name":"a","privateKey":"abc"}'):
            with self.subTest(text), self.assertRaises(ValueError):
                connect.parse_key(text)

    def test_unexpected_balance_answer_is_no_data(self):
        self.accounts = [{"currency": "BTC"}]
        with self.assertRaises(ValueError):
            connect.balances({})

    @unittest.skipUnless(sys.platform == "win32", "Windows encryption")
    def test_windows_encryption_round_trip(self):
        secret = REAL_DPAPI("CryptProtectData", b"hello")
        self.assertNotIn(b"hello", secret)
        self.assertEqual(REAL_DPAPI("CryptUnprotectData", secret), b"hello")


class SignerTests(unittest.TestCase):
    def test_signer_secret_goes_through_stdin_and_errors_stay_vague(self):
        with patch("hedge_desk.connect.shutil.which", return_value="node"), \
                patch("hedge_desk.connect.subprocess.run", return_value=SimpleNamespace(stdout="", stderr="SECRET")) as run:
            with self.assertRaises(ValueError) as caught:
                connect.call(connect.parse_key(KEY), "GET", "/x")
        self.assertNotIn("SECRET", str(run.call_args.args) + str(caught.exception))
        self.assertIn("SECRET", run.call_args.kwargs["input"])


class RouteTests(unittest.TestCase):
    def test_constant_desk_rejects_saved_connections_before_startup(self):
        settings = Settings.load("settings.constant.txt")
        with patch.object(Path, "exists", return_value=True), patch.object(app, "only_one", side_effect=AssertionError), \
                self.assertRaisesRegex(ValueError, "paper test"):
            app.serve("unused", settings, "unused", "127.0.0.1", 0)

    def test_only_one_desk_per_folder(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        first = app.only_one(folder.name)
        with self.assertRaisesRegex(SystemExit, "already running"):
            app.only_one(folder.name)
        first.close()
        app.only_one(folder.name).close()

    def test_connecting_grok_switches_engine_and_book(self):
        folder = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(folder.cleanup)
        self.enterContext(redirect_stdout(StringIO()))
        polls = []
        self.enterContext(patch("hedge_desk.app.poll", side_effect=lambda db, settings, path: polls.append(settings.engine)))
        self.enterContext(patch("hedge_desk.grok.bots", return_value=["Hedge"]))
        Path(folder.name, "connections.json").write_text('{"remote_host": "pc.example.ts.net"}')
        servers, real = [], app.ThreadingHTTPServer
        self.enterContext(patch("hedge_desk.app.ThreadingHTTPServer", side_effect=lambda *a: servers.append(real(*a)) or servers[0]))
        threading.Thread(target=app.serve, args=(f"{folder.name}/desk.db", DEFAULT, "x.csv", "127.0.0.1", 0), daemon=True).start()
        while not servers:
            time.sleep(0.01)
        self.addCleanup(servers[0].shutdown)

        def call(method, path, body=None, headers={"X-Hedge-Desk": "1"}):
            link = http.client.HTTPConnection("127.0.0.1", servers[0].server_port, timeout=5)
            link.request(method, path, json.dumps(body) if body is not None else None, headers)
            answer = link.getresponse()
            data = answer.read()
            link.close()
            return answer.status, json.loads(data) if answer.status in (200, 400) else None

        self.assertEqual(call("POST", "/api/connect/grok", {"bot": "Hedge"}, headers={})[0], 403)
        for name, status in (("pc.example.ts.net", 200), ("pc", 200), ("pc.evil.com", 403), ("evil.example.ts.net", 403)):
            self.assertEqual(call("GET", "/api/state", headers={"Host": name})[0], status)
        self.assertEqual(call("POST", "/api/connect/grok", {"bot": "Other"})[0], 400)
        self.assertEqual(call("POST", "/api/connect/nope", {})[0], 404)
        for proxy in ("Tailscale-User-Login", "X-Forwarded-For"):  # Another device, passed on by Tailscale Serve.
            self.assertEqual(call("POST", "/api/trade/review", {}, headers={"X-Hedge-Desk": "1", proxy: "x"})[0], 403)
        self.assertEqual(call("POST", "/api/connect/coinbase", {"key": "{}"})[0], 400)
        self.assertIsNone(call("GET", "/api/state")[1]["connections"]["grok_bot"])
        self.assertEqual(call("POST", "/api/connect/grok", {"bot": "Hedge"}), (200, {"ok": True}))
        state = call("GET", "/api/state")[1]
        self.assertEqual((state["connections"]["grok_bot"], state["settings"]["engine"]), ("Hedge", "grok"))
        self.assertTrue(Path(folder.name, "desk-grok.db").exists())
        self.assertEqual(call("POST", "/api/connect/grok/off", {})[0], 200)
        self.assertEqual(call("GET", "/api/state")[1]["settings"]["engine"], "rules")


if __name__ == "__main__":
    unittest.main()
