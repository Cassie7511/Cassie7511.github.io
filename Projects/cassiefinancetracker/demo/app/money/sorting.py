"""To sort: the transactions nothing could categorize, grouped by merchant, for the Transactions
page. You pick a category once per merchant; Save remembers it as rules (one per distinct
`rules.suggest_pattern` among the group's rows, so DOORDASH*THAI BASIL and DOORDASH*PHO each get
their own, and a "DOORDASH" rule never catches DOORDASHDASHPASS), the same rules the page's
Remember button makes. "Just these rows" sets them as the user's own edits and saves no rule.

Plaid's category at any confidence (`plaid_categories.suggestion`) is the group's guess: shown,
never applied by itself. No API calls: everything here is local.
"""

from __future__ import annotations

import sqlite3
from collections import Counter
from dataclasses import dataclass

import pandas as pd

from money import db, plaid_categories, rules
from money.analytics import merchant_name
from money.categories import Categories
from money.rules import Rule, suggest_pattern

COLUMNS = ["id", "date", "amount_cents", "raw_description", "merchant", "plaid_category", "account"]


@dataclass(frozen=True)
class Group:
    merchant: str
    direction: str  # "out" (money spent) or "in" (money received): a rule has one
    ids: tuple[str, ...]
    total_cents: int  # money moved, always positive
    first: pd.Timestamp
    last: pd.Timestamp
    example: str
    patterns: tuple[str, ...]  # what Save remembers, most common first
    guess: str | None  # Plaid's, at any confidence

    @property
    def count(self) -> int:
        return len(self.ids)

    @property
    def key(self) -> str:
        return f"{self.direction}:{self.merchant}"


@dataclass(frozen=True)
class Saved:
    changed: int  # the group's rows that now have the category
    rules: tuple[str, ...]  # patterns remembered


def load_unsorted(conn: sqlite3.Connection) -> pd.DataFrame:
    """Rows with no category that aren't transfers, from accounts that aren't hidden, newest first."""
    rows = conn.execute(
        """
        SELECT t.id, t.date, t.amount_cents, t.raw_description, t.merchant, t.plaid_category, a.name
        FROM transactions t JOIN accounts a ON a.id = t.account_id
        WHERE t.category IS NULL AND t.is_transfer = 0 AND a.hidden = 0 AND t.amount_cents != 0
        ORDER BY t.date DESC, t.id
        """
    ).fetchall()
    df = pd.DataFrame([tuple(r) for r in rows], columns=COLUMNS)
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d")
    df["amount_cents"] = df["amount_cents"].astype("int64")
    return df


def to_sort(df: pd.DataFrame, cats: Categories) -> list[Group]:
    """load_unsorted's rows as one group per merchant and direction, the most money first."""
    if df.empty:
        return []
    df = df.assign(
        name=[merchant_name(m, d) for m, d in zip(df["merchant"], df["raw_description"])],
        direction=["out" if a < 0 else "in" for a in df["amount_cents"]],
    )
    groups = []
    for (name, direction), rows in df.groupby(["name", "direction"], sort=False):
        patterns = Counter(p for p in (suggest_pattern(d) for d in rows["raw_description"]) if p)
        guesses = Counter(
            g for g in (plaid_categories.suggestion(c) for c in rows["plaid_category"]) if g in cats.names
        )
        groups.append(
            Group(
                merchant=str(name),
                direction=str(direction),
                ids=tuple(rows["id"]),
                total_cents=int(rows["amount_cents"].abs().sum()),
                first=rows["date"].min(),
                last=rows["date"].max(),
                example=str(rows["raw_description"].iloc[0]),
                patterns=tuple(p for p, _ in patterns.most_common()),
                guess=guesses.most_common(1)[0][0] if guesses else None,
            )
        )
    return sorted(groups, key=lambda g: (-g.total_cents, g.merchant, g.direction))


def save(conn: sqlite3.Connection, group: Group, category: str, cats: Categories, just_these: bool = False) -> Saved:
    """Give the group's rows `category`. Normally as remembered rules, one per pattern that matches
    one of its rows, each in the group's direction; a row no pattern catches is set as the user's own
    edit. With `just_these`, every row is the user's own edit and no rule is saved."""
    if category not in cats.names:
        raise ValueError(f'"{category}" is not a category.')
    placeholders = ",".join("?" * len(group.ids))
    rows = conn.execute(
        f"SELECT id, raw_description, amount_cents FROM transactions WHERE id IN ({placeholders})", group.ids
    ).fetchall()
    remembered: list[str] = []
    uncovered = [r["id"] for r in rows]
    if not just_these:
        for pattern in group.patterns:
            rule = Rule(pattern, category, direction=group.direction)
            caught = [r["id"] for r in rows if r["id"] in uncovered and rule.matches(r["raw_description"], r["amount_cents"])]
            if caught:
                db.add_rule(conn, pattern, category, direction=group.direction)
                remembered.append(pattern)
                uncovered = [i for i in uncovered if i not in caught]
    for txn in uncovered:
        db.set_category(conn, txn, category)
    rules.ensure_applied(conn, cats)
    changed = conn.execute(
        f"SELECT COUNT(*) FROM transactions WHERE id IN ({placeholders}) AND category = ?", (*group.ids, category)
    ).fetchone()[0]
    return Saved(int(changed), tuple(remembered))
