"""An offline stand-in for Plaid that serves the demo's made-up year (demo/), for `money demo`.

`plaid_client.client()` hands out one (`client()` here) when MONEY_DEMO is set, without reading
.env, and only while the app's database is a demo one: the demo fingerprint in its meta table
(`is_demo_database`, which looks without writing to the file or creating a missing one). On any
other database the app acts as if Plaid isn't set up. Nothing here touches the network.

- Two Items (ITEMS): Wells Fargo, for transactions (checking, savings and the card), and Edward
  Jones, for investments. Their access tokens are labels, not secrets.
- /transactions/sync with no cursor serves an Item's records from the committed demo files as
  Plaid rows, oldest first, `count` to a page: Plaid's sign (money out positive), the bank's text
  as both name and original description, posted, no Plaid category, and a transaction_id that's
  the same on every sync (`demo-<mask>-<n>`: the account's n-th row, oldest first). The last page's
  cursor is "demo-end", and from there nothing ever changes.
- /investments/transactions/get serves Edward Jones's cash moves (only its Item has an investment
  account): one per checking or savings row that names EDWARD JONES, on that row's day and with
  its amount at Plaid's sign (money out of the bank is cash into Edward Jones, negative for both),
  a "deposit" when negative and a "withdrawal" otherwise. Newest first, paged by offset and count,
  never past `as_of`; each id (`demo-inv-<n>`: the n-th, oldest first) is the same on every call.
  So the Portfolio's deposits from Plaid are the same money as the bank's Invested rows.
- Balances follow Plaid's convention (a card's `current` is what's owed, positive): each account's
  latest value in demo_balances.csv on or before `as_of` (END unless given), but only while
  `seeding`, as tests/seed.py builds the demo database. Otherwise every `current` is None, so a
  sync in the running demo stores nothing new and writes no balance; only "last synced" moves.
- /investments/holdings/get: what Edward Jones holds (demo.generate.demo_holdings: real funds,
  made-up amounts and prices, adding up to its value on `as_of`; the same shares every day, so the
  prices move with the value), with their securities, also only
  while `seeding`. Otherwise no holdings, so the running demo's sync keeps the seeded snapshot.
- Connecting (Link, the public token exchange, Sandbox tokens) and removing a connection raise
  PlaidError("DEMO"): the demo's banks are made up, and Connect with Plaid says so instead of
  offering Start (the Accounts page has no Disconnect and delete in the demo).
"""

from __future__ import annotations

import os
import re
import sqlite3
from contextlib import closing
from datetime import date, timedelta
from functools import cached_property
from pathlib import Path

from demo.generate import ACCOUNTS, BALANCES, DEMO_DIR, END, app_name, demo_holdings, read_balances
from money import balances, db
from money.import_wf import ParsedRow, parse_wf_csv
from money.plaid_client import Env, Plaid, PlaidError
from money.plaid_sync import HISTORY_DONE

DEMO_FINGERPRINT_KEY = "demo_fingerprint"  # the meta key tests/seed.py stores in every demo database
ITEMS = (  # (item_id, institution, access_token, product)
    ("demo-item-wells-fargo", "Wells Fargo", "demo-token-wells-fargo", "transactions"),
    ("demo-item-edward-jones", "Edward Jones", "demo-token-edward-jones", "investments"),
)
END_CURSOR = "demo-end"  # after the last page: nothing new, ever
INVESTMENT_PAYEE = "EDWARD JONES"  # a bank row naming it is money to (or back from) Edward Jones
INVESTMENT_FROM = ("checking", "savings")  # the accounts whose rows can be that money
_PAGE_CURSOR = re.compile(r"demo-offset-(\d+)")  # a page after the first: the rows already served
NOT_CONNECTING = "The demo doesn't connect to Plaid."
# The app's account type → Plaid's (type, subtype), which plaid_link.app_type reads back.
PLAID_TYPES = {
    "checking": ("depository", "checking"),
    "savings": ("depository", "savings"),
    "credit": ("credit", "credit card"),
    "investment": ("investment", "brokerage"),
}


def _item_accounts(access_token: str) -> list[tuple]:
    """The ACCOUNTS behind one of ITEMS' access tokens, in ACCOUNTS order."""
    institution = next((inst for _, inst, token, _ in ITEMS if token == access_token), None)
    if institution is None:
        raise PlaidError("INVALID_ACCESS_TOKEN", "The demo doesn't know this connection.")
    return [account for account in ACCOUNTS if account[3] == institution]


def _account_id(mask: str) -> str:
    return f"demo-account-{mask}"


def _statement(filename: str) -> list[ParsedRow]:
    """One account's records file, oldest first (the file is newest first)."""
    return parse_wf_csv((DEMO_DIR / filename).read_text(encoding="utf-8"))[::-1]


def _plaid_rows(mask: str, filename: str) -> list[dict]:
    """One account's records file as Plaid transactions, oldest first."""
    rows = _statement(filename)
    return [
        {
            "transaction_id": f"demo-{mask}-{n:04d}",
            "account_id": _account_id(mask),
            "amount": -row.amount_cents / 100,  # Plaid's sign: money out is positive
            "iso_currency_code": "USD",
            "date": row.date,
            "authorized_date": None,
            "name": row.raw_description,
            "merchant_name": None,
            "original_description": row.raw_description,
            "pending": False,
            "pending_transaction_id": None,
            "personal_finance_category": None,
        }
        for n, row in enumerate(rows, start=1)
    ]


def _investment_rows(mask: str) -> list[dict]:
    """The investment account's cash moves as Plaid's investment transactions (InvestmentTransaction),
    oldest first: one per INVESTMENT_FROM row that names INVESTMENT_PAYEE, numbered in that order."""
    rows = sorted(  # by day; on one day, ACCOUNTS order, then oldest first, as transactions_sync orders them
        (row for _, _, kind, _, filename in ACCOUNTS if kind in INVESTMENT_FROM
         for row in _statement(filename) if INVESTMENT_PAYEE in row.raw_description),
        key=lambda row: row.date,
    )
    return [
        {
            "investment_transaction_id": f"demo-inv-{n}",
            "account_id": _account_id(mask),
            "security_id": None,
            "date": row.date,
            "name": "Deposit" if row.amount_cents < 0 else "Withdrawal",
            "quantity": 0.0,
            "amount": row.amount_cents / 100,  # out of the bank is into Edward Jones: negative for both
            "price": 0.0,
            "fees": None,
            "type": "cash",
            "subtype": "deposit" if row.amount_cents < 0 else "withdrawal",
            "iso_currency_code": "USD",
            "unofficial_currency_code": None,
        }
        for n, row in enumerate(rows, start=1)
    ]


def _start(cursor: str | None, total: int) -> int:
    """How many of the Item's rows came before this cursor's page."""
    if cursor is None:
        return 0
    if cursor == END_CURSOR:
        return total
    page = _PAGE_CURSOR.fullmatch(cursor)
    if page is None or int(page[1]) > total:
        raise PlaidError("INVALID_FIELD", "The demo doesn't know this cursor.")
    return int(page[1])


class DemoPlaid(Plaid):
    """The demo's Plaid (see the module docstring). `seeding`: answer with balances, as when the
    demo database is built; `as_of`: the day those balances are for (END unless given)."""

    def __init__(self, seeding: bool = False, as_of: date | None = None):
        self.env: Env = "demo"
        self.seeding = seeding
        self.as_of = as_of or END

    # --- Connecting: never

    def create_link_token(self, products: list[str], access_token: str | None = None) -> dict:
        raise PlaidError("DEMO", NOT_CONNECTING)

    def get_link_token(self, link_token: str) -> dict:
        raise PlaidError("DEMO", NOT_CONNECTING)

    def exchange_public_token(self, public_token: str) -> dict:
        raise PlaidError("DEMO", NOT_CONNECTING)

    def sandbox_public_token(self, institution_id: str, products: list[str]) -> str:
        raise PlaidError("DEMO", NOT_CONNECTING)

    def remove_item(self, access_token: str) -> dict:
        raise PlaidError("DEMO", NOT_CONNECTING)

    # --- The made-up year

    def get_accounts(self, access_token: str) -> dict:
        return {"accounts": self._accounts(access_token), "request_id": "demo"}

    def transactions_sync(self, access_token: str, cursor: str | None, count: int = 500) -> dict:
        accounts = self._accounts(access_token)
        rows = sorted(  # the Item's rows by day; on one day, ACCOUNTS order, then reverse file order (as generated)
            (txn for _, mask, _, _, filename in _item_accounts(access_token) if filename
             for txn in _plaid_rows(mask, filename)),
            key=lambda txn: txn["date"],
        )
        start = _start(cursor, len(rows))
        end = min(start + count, len(rows))
        return {
            "added": rows[start:end],
            "modified": [],
            "removed": [],
            "accounts": accounts,
            "has_more": end < len(rows),
            "next_cursor": f"demo-offset-{end}" if end < len(rows) else END_CURSOR,
            "transactions_update_status": HISTORY_DONE,
            "request_id": "demo",
        }

    def investments_holdings(self, access_token: str) -> dict:
        accounts = self._accounts(access_token)  # an unknown token raises, as every call here does
        holdings, securities = [], {}
        for name, mask, kind, _, _ in _item_accounts(access_token) if self.seeding else ():
            values = self._values.get(app_name(name, mask), [])
            known = [cents for day, cents in values if day <= self.as_of]
            if kind != "investment" or not known:
                continue
            at_end = [cents for day, cents in values if day <= END]
            for h in demo_holdings(known[-1], at_end[-1] if at_end else None, day_before=self.as_of == END - timedelta(days=1)):
                holdings.append({
                    "account_id": _account_id(mask),
                    "security_id": h.security_id,
                    "quantity": h.quantity,
                    "institution_price": h.price,
                    "institution_price_as_of": self.as_of,
                    "institution_price_datetime": None,
                    "institution_value": h.value_cents / 100,
                    "cost_basis": None if h.cost_basis_cents is None else h.cost_basis_cents / 100,
                    "iso_currency_code": "USD",
                    "unofficial_currency_code": None,
                    "vested_quantity": None,
                    "vested_value": None,
                    "tax_lots": [],
                })
                securities[h.security_id] = {
                    "security_id": h.security_id, "isin": None, "cusip": None, "sedol": None,
                    "institution_security_id": None, "institution_id": None, "proxy_security_id": None,
                    "name": h.name, "ticker_symbol": h.ticker, "is_cash_equivalent": h.type == "cash",
                    "type": h.type, "close_price": None, "close_price_as_of": None, "iso_currency_code": "USD",
                    "unofficial_currency_code": None, "market_identifier_code": None, "sector": None,
                    "industry": None, "cfi_code": None, "figi": None, "option_contract": None, "fixed_income": None,
                }
        return {"accounts": accounts, "holdings": holdings, "securities": list(securities.values()),
                "request_id": "demo"}

    def investments_transactions(self, access_token: str, start: date, end: date, offset: int = 0,
                                 count: int = 500, async_update: bool = False) -> dict:
        accounts = self._accounts(access_token)  # an unknown token raises, as every call here does
        in_range = [  # an Item without an investment account (Wells Fargo) has none
            txn for _, mask, kind, _, _ in _item_accounts(access_token) if kind == "investment"
            for txn in _investment_rows(mask) if start <= txn["date"] <= min(end, self.as_of)
        ][::-1]  # newest first, as Plaid lists them
        return {
            "accounts": accounts,
            "securities": [],
            "investment_transactions": in_range[offset:offset + count],
            "total_investment_transactions": len(in_range),
            "request_id": "demo",
        }

    def _accounts(self, access_token: str) -> list[dict]:
        """The Item's accounts as Plaid lists them (AccountBase)."""
        accounts = []
        for name, mask, kind, _, _ in _item_accounts(access_token):
            plaid_type, subtype = PLAID_TYPES[kind]
            accounts.append({
                "account_id": _account_id(mask),
                "name": name,
                "official_name": None,
                "mask": mask,
                "type": plaid_type,
                "subtype": subtype,
                "balances": {
                    "available": None,
                    "current": self._current(app_name(name, mask), kind),
                    "limit": None,
                    "iso_currency_code": "USD",
                    "unofficial_currency_code": None,
                },
            })
        return accounts

    def _current(self, app_account: str, kind: str) -> float | None:
        """Plaid's `current` for an account: None unless seeding, else its latest value on or
        before as_of (a card's owed amount positive, as Plaid gives it)."""
        if not self.seeding:
            return None
        known = [cents for day, cents in self._values.get(app_account, []) if day <= self.as_of]
        return balances.entered_cents(kind, known[-1]) / 100 if known else None

    @cached_property
    def _values(self) -> dict[str, list[tuple[date, int]]]:
        """demo_balances.csv: app account name → (day, stored cents), oldest first."""
        values: dict[str, list[tuple[date, int]]] = {}
        for name, day, cents in read_balances((DEMO_DIR / BALANCES).read_text(encoding="utf-8")):
            values.setdefault(name, []).append((day, cents))
        return {name: sorted(rows) for name, rows in values.items()}


def is_demo_database(path: Path) -> bool:
    """Whether `path` is a demo database: an existing file whose meta table has the demo
    fingerprint. It's opened read-only, so this never writes to it or creates a missing one."""
    if not path.is_file():
        return False
    try:
        with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as conn:
            row = conn.execute("SELECT 1 FROM meta WHERE key = ?", (DEMO_FINGERPRINT_KEY,)).fetchone()
    except sqlite3.Error:  # not a database at all, or one without a meta table
        return False
    return row is not None


def running() -> bool:
    """Whether the app is showing the demo: `money demo` (MONEY_DEMO) on a demo database."""
    return bool(os.environ.get("MONEY_DEMO")) and is_demo_database(db.default_db_path())


def client() -> DemoPlaid | None:
    """The demo's Plaid while the app's database is a demo one; None on any other (as if Plaid
    weren't set up)."""
    return DemoPlaid() if is_demo_database(db.default_db_path()) else None
