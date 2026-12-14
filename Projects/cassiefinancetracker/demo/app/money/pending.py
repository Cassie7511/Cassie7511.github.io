"""Pending transactions in the Overview's totals (the user's call, 2026-12-14): a paycheck or a
charge counts in its month as soon as Plaid sees it pending, not only once the bank posts it.

`plaid_pending` (plaid_sync) holds them, apart from `transactions`. `load_pending` gives them as
transaction rows (db.TRANSACTION_COLUMNS, ids `pending:<transaction_id>`), filed as a posted row
would be: the first rule that matches (rules.load_rules: remembered, local, then rules.yaml), else
Plaid's category when it's sure (plaid_categories.category_for), else none; a Transfer rule, or no
rule or Plaid category and transfers.TRANSFER_PATTERNS in the description, flags it as a transfer.
They're never paired, and nothing about them is stored: when one posts, the sync swaps it for the
posted row, which the rules then file for good.

Balances count pending on their own (balances.net_worth's `pending`): a frame with these rows in
must never go to net_worth, or they'd count twice.
"""

from __future__ import annotations

import sqlite3

import pandas as pd

from money import db, plaid_categories, rules, transfers
from money.categories import Categories

PENDING_ID_PREFIX = "pending:"


def _file(description: str, amount_cents: int, plaid_category, confidence, rule_list, cats: Categories):
    """(category, category_source, is_transfer) for one pending row."""
    rule = rules.first_match(rule_list, description, amount_cents)
    if rule is not None:
        return rule.category, "rule", rule.category in cats.transfer
    mapped = plaid_categories.category_for(plaid_category, confidence)
    if mapped:
        return mapped, "plaid", False
    return None, None, any(p in description.upper() for p in transfers.TRANSFER_PATTERNS)


def load_pending(conn: sqlite3.Connection, rule_list: list[rules.Rule], cats: Categories,
                 include_hidden: bool = True) -> pd.DataFrame:
    """Every pending row as a transaction row, newest first; include_hidden=False leaves out hidden
    accounts' rows."""
    where = "" if include_hidden else "WHERE a.hidden = 0"
    rows = conn.execute(
        f"""
        SELECT p.transaction_id, p.account_id, a.name, a.type, p.date, p.amount_cents, p.description,
               p.plaid_category, p.plaid_confidence
        FROM plaid_pending p JOIN accounts a ON a.id = p.account_id
        {where}
        ORDER BY p.date DESC, p.transaction_id
        """
    ).fetchall()
    records = []
    for tid, account_id, name, kind, day, cents, description, plaid_category, confidence in rows:
        category, source, is_transfer = _file(description, cents, plaid_category, confidence, rule_list, cats)
        records.append((PENDING_ID_PREFIX + tid, account_id, name, kind, day, cents, description, None,
                        category, source, is_transfer, None))
    df = pd.DataFrame(records, columns=db.TRANSACTION_COLUMNS)
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d")
    df["amount_cents"] = df["amount_cents"].astype("int64")
    df["is_transfer"] = df["is_transfer"].astype(bool)
    return df


def with_pending(posted: pd.DataFrame, waiting: pd.DataFrame) -> pd.DataFrame:
    """The posted rows and the pending ones together, newest first, for totals and the charts; never
    for balances (see the module docstring)."""
    if waiting.empty:
        return posted
    if posted.empty:
        return waiting
    both = pd.concat([posted, waiting], ignore_index=True)
    return both.sort_values(["date", "id"], ascending=[False, True], kind="stable").reset_index(drop=True)
