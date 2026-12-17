"""The user's own Grok Bot and Coinbase connections. Coinbase is view only unless the user turns trading on; the key is encrypted to this Windows login."""

import base64
import ctypes
import json
import math
import os
import shutil
import subprocess
import threading
import sys
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from . import feeds

SIGNER = Path(__file__).with_name("coinbase.mjs")
MIN_VALUE = 1  # Dollars; smaller balances are dust.
CASH = {"USD", "USDC", "USDT", "DAI", "PYUSD", "EURC", "EUR", "GBP"}


class Blob(ctypes.Structure):
    _fields_ = [("size", ctypes.c_uint32), ("data", ctypes.c_void_p)]


def _dpapi(name, data):
    if sys.platform != "win32":
        raise ValueError("Saving a Coinbase key needs Windows")
    buffer = ctypes.create_string_buffer(data, len(data))
    source, result = Blob(len(data), ctypes.cast(buffer, ctypes.c_void_p)), Blob()
    # 1 = never show a Windows prompt.
    if not getattr(ctypes.windll.crypt32, name)(ctypes.byref(source), None, None, None, None, 1, ctypes.byref(result)):
        raise ValueError("Windows could not read the saved Coinbase key; connect it again")
    try:
        return ctypes.string_at(result.data, result.size)
    finally:
        ctypes.windll.kernel32.LocalFree(ctypes.c_void_p(result.data))


def parse_key(text):
    try:
        data = json.loads(text)
        name, secret = data.get("name") or data["id"], data["privateKey"]
    except (ValueError, KeyError, AttributeError, TypeError):
        raise ValueError("That is not a Coinbase API key file") from None
    if not isinstance(name, str) or not isinstance(secret, str) or "PRIVATE KEY" not in secret:
        raise ValueError("Wrong key type. Create the key again with the ECDSA signature algorithm")
    return {"name": name, "privateKey": secret}


def call(key, method, path, query="", body=None, refused=False):
    """One Coinbase request. With refused=True a clear refusal (4xx) returns None instead of raising."""
    node = shutil.which("node")
    if not node:
        raise ValueError("Node.js is not installed")
    request = {**key, "method": method, "path": path, "query": query, **({"body": body} if body else {})}
    try:
        result = subprocess.run([node, str(SIGNER)], input=json.dumps(request), capture_output=True, encoding="utf-8", timeout=30)
        answer = json.loads(result.stdout)
    except (subprocess.TimeoutExpired, ValueError):
        # Never pass stderr on: it could quote the input.
        raise ValueError("Could not reach Coinbase") from None
    status = answer["status"]
    if refused and (status == 0 or 400 <= status < 500 and status != 408):
        return None
    if status != 200:
        raise ValueError({0: "Coinbase key could not be read; it must use ECDSA", 401: "Coinbase rejected the key"}
                         .get(status, f"Coinbase error {status}"))
    return answer["body"]


def check_key(key, trading=False):
    """Returns the account id. Moving money out is never allowed; trading only after the user turned it on."""
    can = call(key, "GET", "/key_permissions")
    # Only an explicit false passes; a missing field is not proof.
    if can.get("can_transfer") is not False:
        raise ValueError("This key can move money out of Coinbase. Create one with Transfer turned off")
    if can.get("can_view") is not True:
        raise ValueError("This key cannot view balances. Turn on the View permission")
    if trading and can.get("can_trade") is not True:
        raise ValueError("This key cannot trade. Create one with View and Trade turned on")
    if not trading and can.get("can_trade") is not False:
        raise ValueError("This key can trade. Create one with only the View permission")
    try:
        return str(uuid.UUID(can.get("portfolio_uuid")))
    except (ValueError, TypeError, AttributeError):
        raise ValueError("Coinbase did not say which account this key belongs to") from None


def balances(key):
    try:
        return _balances(key)
    except (KeyError, TypeError):
        raise ValueError("Coinbase sent an answer the desk does not understand") from None


def _balances(key):
    totals, cursor = {}, ""
    for _ in range(20):
        page = call(key, "GET", "/accounts", f"?limit=250{cursor}")
        for account in page["accounts"]:
            amount = float(account["available_balance"]["value"]) + float((account.get("hold") or {}).get("value", 0))
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("Coinbase returned an invalid balance")
            totals[account["currency"]] = totals.get(account["currency"], 0) + amount
        if not page.get("has_next"):
            return {s: q for s, q in totals.items() if q > 0}
        cursor = f"&cursor={quote(page["cursor"], safe="")}"
    raise ValueError("Coinbase returned too many accounts")


class Connections:
    def __init__(self, path):
        self.path = Path(path)
        self.saved = json.loads(self.path.read_text(encoding="utf-8")) if self.path.exists() else {}
        self.skipped, self.known, self.lock = [], set(), threading.Lock()

    def save(self, **changes):
        with self.lock:  # The poll thread saves too; it must never undo a pause.
            saved = {**self.saved, **changes}
            temporary = self.path.with_suffix(".tmp")
            temporary.write_text(json.dumps(saved), encoding="utf-8")
            os.replace(temporary, self.path)
            self.saved = saved

    def connect_coinbase(self, text, trading=False):
        key = parse_key(text)
        account = check_key(key, trading)
        if trading and account != self.saved.get("account"):
            raise ValueError("This key belongs to a different Coinbase portfolio than the one with paper results")
        if not trading and not self.priced(balances(key)):
            raise ValueError("The key works, but no coins worth $1 or more were found")
        secret = _dpapi("CryptProtectData", json.dumps(key).encode())
        self.save(coinbase=base64.b64encode(secret).decode(), account=account, trading=trading, auto=False)  # Trading starts with the user approving each trade.

    def key(self):
        """The saved key and its account, with its permissions checked every time in case they were changed later."""
        saved = self.saved  # One reading: the page may disconnect or turn trading on meanwhile.
        if not saved.get("coinbase"):
            raise ValueError("Coinbase is not connected")
        key = json.loads(_dpapi("CryptUnprotectData", base64.b64decode(saved["coinbase"])))
        return key, check_key(key, bool(saved.get("trading")))

    def holdings(self, sold=lambda key, account: {}):
        key, account = self.key()
        extra = sold(key, account)
        amounts = balances(key)
        for symbol, amount in extra.items():
            amounts[symbol] = round(amounts.get(symbol, 0) + amount, 12)
        coins = self.priced(amounts)
        if not coins:
            raise ValueError("No coins worth $1 or more on Coinbase")
        return coins

    def priced(self, amounts):
        """Coins the desk can measure. Cash needs no hedge; dust and coins without a month of prices are listed as skipped."""
        market, kept, skipped = feeds.scan(), {}, []
        for symbol, amount in sorted(amounts.items()):
            if symbol in CASH:
                continue
            if symbol not in self.known:
                if symbol not in market or market[symbol]["price"] * amount < MIN_VALUE:
                    skipped.append(symbol)
                    continue
                try:
                    feeds.candles(symbol, int(time.time()))
                except ValueError:
                    skipped.append(symbol)
                    continue
                self.known.add(symbol)  # Once measured, a later price gap stops the poll instead of shrinking the book.
            kept[symbol] = amount
        self.skipped = skipped
        return kept

    def public(self, settings):
        return {"coinbase": bool(self.saved.get("coinbase")), "skipped": self.skipped,
                "trading": bool(self.saved.get("coinbase") and self.saved.get("trading")),
                "auto": bool(self.saved.get("coinbase") and self.saved.get("trading") and self.saved.get("auto")),
                "grok_bot": settings.grok_bot if settings.engine == "grok" else None}
