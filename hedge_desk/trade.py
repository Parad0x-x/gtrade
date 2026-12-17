"""Real Coinbase orders, approved by the user or sent by automatic mode after they turned it on. These limits bind every ticket."""

import sqlite3
import threading
import time
import uuid
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from decimal import ROUND_DOWN, ROUND_UP, Decimal

from . import feeds
from .connect import call
from .feeds import DAY

CAP = Decimal(10)  # Dollars in open real trades.
MIN_ORDER = Decimal(1)  # Coinbase's smallest order.
MIN_SELL = Decimal("1.10")  # Leaves enough after fees to buy the coin back.
OPEN = Decimal("1.05")  # A coin counts as hedged while this much of its money is waiting to buy back.
MAX_TRADES = 4  # Approved tickets per UTC day.
MAX_LOSS = Decimal(2)  # Dollars, over the life of the account's real trades.
SLIP = Decimal("0.01")  # An order fills within 1% of the price shown, or not at all.
TICKET_S = 120
FRESH_S = 900  # Automatic mode only copies a hedge this soon after the desk opened it, never an old one at a new price.
DONE = {"FILLED", "CANCELLED", "EXPIRED", "FAILED"}


def step(value, increment, rounding):
    return (value / increment).to_integral_value(rounding) * increment


@contextmanager
def readable():
    try:
        yield
    except (KeyError, TypeError, ArithmeticError):
        raise ValueError("Coinbase sent an answer the desk does not understand") from None


class Trader:
    def __init__(self, path):
        self.path, self.ticket, self.lock = path, None, threading.Lock()
        with closing(self.db()) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS orders (
                client_id TEXT PRIMARY KEY, ts INTEGER, account TEXT, ticket TEXT, kind TEXT, side TEXT, symbol TEXT,
                size TEXT, limit_price TEXT, status TEXT, order_id TEXT, filled TEXT, value TEXT, fees TEXT)""")

    def db(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        return db

    def orders(self, account):
        with closing(self.db()) as db:
            return [dict(r) for r in db.execute("SELECT * FROM orders WHERE account=? ORDER BY ts DESC, rowid DESC", (account,))]

    def update(self, client_id, **changes):
        with closing(self.db()) as db, db:
            db.execute(f"UPDATE orders SET {', '.join(f'{k}=?' for k in changes)} WHERE client_id=?",
                       (*changes.values(), client_id))

    def books(self, account):
        """Per coin: dollars received and not yet spent buying back, and coins sold and not yet bought back."""
        out = {}
        for o in self.orders(account):
            cash, coins = out.get(o["symbol"], (Decimal(0), Decimal(0)))
            value, fees, filled = (Decimal(o[k] or 0) for k in ("value", "fees", "filled"))
            out[o["symbol"]] = (cash + value - fees, coins + filled) if o["side"] == "SELL" else (cash - value - fees, coins - filled)
        return out

    def summary(self, account, prices):
        books, orders = self.books(account), self.orders(account)
        known = all(s in prices for s, (_, coins) in books.items() if coins)
        pnl = sum((cash - coins * Decimal(str(prices[s])) for s, (cash, coins) in books.items() if coins or cash), Decimal(0)) if known else None
        today = int(time.time()) // DAY * DAY
        return {"open": {s: float(cash) for s, (cash, _) in books.items() if cash >= OPEN},
                "pnl": None if pnl is None else float(pnl), "trades_today": len({o["ticket"] for o in orders if o["ts"] >= today}),
                "unresolved": sum(o["status"] not in DONE for o in orders), "orders": orders[:12],
                "cap": float(CAP), "max_trades": MAX_TRADES, "max_loss": float(MAX_LOSS)}

    def sold(self, key, account):
        """Coins out on a real hedge. They still count as held, so the desk does not read its own sale as a crash."""
        with readable():
            self.reconcile(key, account)
        return {s: float(coins) for s, (cash, coins) in self.books(account).items() if cash >= OPEN and coins > 0}

    def settle(self, key, order, seconds=0):
        """Copy the real result of an order from Coinbase. Returns True once it can no longer change."""
        deadline = time.time() + seconds
        while True:
            real = call(key, "GET", f"/orders/historical/{order['order_id']}")["order"]
            done = real["status"] in DONE
            if done:
                self.update(order["client_id"], status=real["status"], filled=real["filled_size"],
                            value=real["filled_value"], fees=real["total_fees"])
            if done or time.time() >= deadline:
                return done
            time.sleep(1)

    def reconcile(self, key, account):
        """Find out what happened to orders whose answer was lost. They are looked up, never sent again."""
        for o in self.orders(account):
            if o["status"] in DONE:
                continue
            if not o["order_id"]:
                since = datetime.fromtimestamp(o["ts"] - 3600, UTC)  # Wide, in case this PC's clock is fast..strftime("%Y-%m-%dT%H:%M:%SZ")
                page = call(key, "GET", "/orders/historical/batch", f"?product_ids={o['symbol']}-USDC&start_date={since}&limit=250")
                found = next((r["order_id"] for r in page["orders"] if r["client_order_id"] == o["client_id"]), None)
                if not found:
                    # The signed request expires after 2 minutes; 10 leaves time for Coinbase to list a slow order.
                    if time.time() - o["ts"] > 600 and not page.get("has_next"):
                        self.update(o["client_id"], status="FAILED")
                    continue
                o["order_id"] = found
                self.update(o["client_id"], order_id=found)
            self.settle(key, o)
        if any(o["status"] not in DONE for o in self.orders(account)):
            raise ValueError("An earlier order is still being confirmed with Coinbase. Try again in a few minutes")

    def order(self, key, side, symbol, size=None, budget=None):
        product = feeds.request(f"https://api.coinbase.com/api/v3/brokerage/market/products/{symbol}-USDC")
        if product["product_id"] != f"{symbol}-USDC" or product["status"] != "online" or any(
                product[k] for k in ("trading_disabled", "is_disabled", "cancel_only", "post_only", "view_only")):
            raise ValueError(f"{symbol} cannot be traded for USDC right now")
        price, tick, lot = (Decimal(product[k]) for k in ("price", "price_increment", "base_increment"))
        if not price.is_finite() or price <= 0:
            raise ValueError(f"No price for {symbol}")
        sell = side == "SELL"
        limit = step(price * (1 - SLIP if sell else 1 + SLIP), tick, ROUND_UP if sell else ROUND_DOWN)

        def preview(amount):
            body = {"product_id": f"{symbol}-USDC", "side": side,
                    "order_configuration": {"sor_limit_ioc": {"base_size": f"{amount:f}", "limit_price": f"{limit:f}"}}}
            answer = call(key, "POST", "/orders/preview", body=body)
            if answer.get("errs"):
                raise ValueError(f"Coinbase would refuse the {symbol} order: {', '.join(map(str, answer['errs']))[:150]}")
            return body, Decimal(answer["commission_total"]), Decimal(answer["order_total"])

        if budget is not None:
            # Spend only what the sale brought in, fee included.
            amount = step(budget / limit, lot, ROUND_DOWN)
            if amount * limit < MIN_ORDER:
                return None
            # Ask about a little less first: the full amount plus its fee is more than the sale brought in, and Coinbase would refuse it.
            probe = step(amount / Decimal("1.02"), lot, ROUND_DOWN)
            _, fee, _ = preview(probe)
            size = amount / (1 + fee / (probe * price))
        size = step(size, lot, ROUND_DOWN)
        if size * limit < (MIN_SELL if sell else MIN_ORDER) or size < Decimal(product["base_min_size"]):
            return None
        body, fee, total = preview(size)
        return {"side": side, "symbol": symbol, "size": f"{size:f}", "limit_price": f"{limit:f}", "price": float(price),
                "value": float(size * price), "fee": float(fee), "total": float(total), "body": body}

    def prepare(self, key, account, kind, slot=None, prices=None):
        """Price one ticket. Sends nothing."""
        with self.lock, readable():
            return self._prepare(key, account, kind, slot, prices or {})

    def _prepare(self, key, account, kind, slot, prices):
        self.ticket = None
        self.reconcile(key, account)
        info = self.summary(account, prices)
        if kind == "CLOSE":
            # Buying back is always allowed, so a limit can never trap anyone in a hedge.
            orders = [self.order(key, "BUY", s, budget=Decimal(str(cash))) for s, cash in info["open"].items()]
        else:
            if info["open"]:
                raise ValueError("A real hedge is already open")
            if info["trades_today"] + 2 > MAX_TRADES:
                raise ValueError("Daily trade limit reached. One trade is always kept back for closing")
            if info["pnl"] is None:
                raise ValueError("No price for a coin traded before, so the loss limit cannot be checked")
            if info["pnl"] <= -MAX_LOSS:
                raise ValueError("The loss limit is reached, so no new trades")
            sells = {s: Decimal(str(q)) for s, q in slot["quantities"].items() if q > 0 and s in prices}
            worth = sum(q * Decimal(str(prices[s])) for s, q in sells.items())
            # 1% under the cap leaves room for the price to move between this ticket and the fill.
            scale = min(Decimal(1), CAP * (1 - SLIP) / worth) if worth else Decimal(0)
            orders = [self.order(key, "SELL", s, size=q * scale) for s, q in sells.items()]
        orders = [o for o in orders if o]
        if not orders:
            raise ValueError("Every part of this trade is under Coinbase's $1 minimum")
        if kind == "OPEN" and sum(Decimal(o["size"]) * Decimal(str(o["price"])) for o in orders) > CAP:
            raise ValueError("Prices moved and the trade is over the $10 limit. Review it again")
        self.ticket = {"id": uuid.uuid4().hex, "kind": kind, "orders": orders, "expires": int(time.time()) + TICKET_S,
                       "account": account, "slot": slot and slot["id"]}
        return {k: self.ticket[k] for k in ("id", "kind", "expires")} | {
            "now": int(time.time()),
            "orders": [{k: v for k, v in o.items() if k != "body"} for o in orders]}

    def follow(self, key, account, slot, closed, prices, commit):
        """Automatic mode: copy the desk's hedge once. commit(kind) runs just before sending and raises if the user paused."""
        info = self.summary(account, prices)
        if info["open"]:
            if not closed:
                return None
            if info["trades_today"] >= MAX_TRADES:
                raise ValueError("The desk closed its hedge but today's trades are used up. Review the buy back, or it is tried tomorrow")
            kind = "CLOSE"
        elif slot and not slot["copied"] and time.time() - slot["ts"] <= FRESH_S:
            kind = "OPEN"
        else:
            return None
        ticket = self.prepare(key, account, kind, slot, prices)
        commit(kind)
        self.approve(key, account, ticket["id"], slot and slot["id"])
        return kind

    def approve(self, key, account, ticket_id, slot_id):
        """Send one prepared ticket, once."""
        with self.lock:
            ticket, self.ticket = self.ticket, None
            if not ticket or ticket["id"] != ticket_id or ticket["account"] != account:
                raise ValueError("That ticket is no longer valid. Review the trade again")
            if time.time() > ticket["expires"]:
                raise ValueError("The ticket expired. Review the trade again")
            if ticket["kind"] == "OPEN" and ticket["slot"] != slot_id:
                raise ValueError("The desk changed its mind since this ticket. Review the trade again")
            for o in ticket["orders"]:
                client_id = str(uuid.uuid4())
                with closing(self.db()) as db, db:
                    # Written down before it is sent, so a crash can never hide an order.
                    db.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                               (client_id, int(time.time()), account, ticket["id"], ticket["kind"], o["side"], o["symbol"],
                                o["size"], o["limit_price"], "SENDING", None, None, None, None))
                try:
                    answer = call(key, "POST", "/orders", body={**o["body"], "client_order_id": client_id}, refused=True)
                    refused = answer is None or answer.get("success") is False
                    if not refused:
                        order_id = answer["success_response"]["order_id"]
                        self.update(client_id, order_id=order_id, status="OPEN")
                        self.settle(key, {"client_id": client_id, "order_id": order_id}, seconds=10)
                except (ValueError, KeyError, TypeError, AttributeError):
                    raise ValueError(f"No clear answer from Coinbase for {o['symbol']}. The order may have filled. "
                                     "It is being checked and will not be sent again") from None
                if refused:
                    self.update(client_id, status="FAILED")
                    reason = ((answer or {}).get("error_response") or {}).get("message") or "no reason given"
                    raise ValueError(f"Coinbase refused the {o['symbol']} order: {reason[:150]}. Later orders were not sent")
