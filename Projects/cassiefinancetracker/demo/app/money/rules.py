"""Category rules: text in a transaction's description decides its category.

Three layers, checked in this order; the first matching rule wins:
  remembered  rules saved from the Transactions page ("Remember"), newest first
  local       rules.local.yaml: your own names (landlord, roommates, family); gitignored
  default     rules.yaml: general merchants (Safeway → Groceries, ...)
When no rule matches, Plaid's own category is used if Plaid is highly confident of it
(money/plaid_categories.py); the category_source says which ('rule' or 'plaid'). A category you
set by hand is never changed by either.

Rules also settle transfers: a rule whose category is in the transfer group (Transfer, Deposit)
leaves the row out of totals, and any other rule, like Plaid's category (never a transfer one),
overrides the automatic "ONLINE TRANSFER" pattern and amount pairing (money/transfers.py). Your
own Transfer ticks still win.

Rules apply lazily: pages call `ensure_applied`, which re-checks every row when the rules
change and otherwise only rows imported since the last check.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path
from typing import Literal

import pandas as pd
import yaml

from money import account_settings, db, plaid_categories, transfers
from money.categories import Categories, load_yaml
from money.import_wf import normalize_description

DEFAULT_RULES_PATH = db.PROJECT_ROOT / "rules.yaml"
ENGINE_VERSION = "2"  # bump when matching or applying changes, so every row is re-checked (2: Plaid's category)

Match = Literal["contains", "regex"]
Direction = Literal["any", "in", "out"]


def local_rules_path() -> Path:
    override = os.environ.get("MONEY_RULES")
    return Path(override) if override else db.PROJECT_ROOT / "rules.local.yaml"


@dataclass(frozen=True)
class Rule:
    pattern: str
    category: str
    match: Match = "contains"
    direction: Direction = "any"
    source: str = field(default="default", compare=False)
    id: int | None = field(default=None, compare=False)

    def matches(self, description: str, amount_cents: int) -> bool:
        return self.matches_text(normalize_description(description), amount_cents)

    def matches_text(self, text: str, amount_cents: int) -> bool:
        """`matches` for a description that's already been through normalize_description."""
        if self.direction == "in" and amount_cents <= 0:
            return False
        if self.direction == "out" and amount_cents >= 0:
            return False
        if self.match == "regex":
            return re.search(self.pattern, text, re.IGNORECASE) is not None
        return self._needle in text

    @cached_property
    def _needle(self) -> str:
        return normalize_description(self.pattern)


def _check(rule: Rule, cats: Categories, where: str) -> Rule:
    if rule.category not in cats.names:
        raise ValueError(f"{where}: category {rule.category!r} isn't in categories.yaml")
    if rule.direction not in db.RULE_DIRECTIONS:
        raise ValueError(f"{where}: direction {rule.direction!r} must be one of {', '.join(db.RULE_DIRECTIONS)}")
    if rule.match == "regex":
        try:
            re.compile(rule.pattern)
        except re.error as err:
            raise ValueError(f"{where}: bad regex {rule.pattern!r} ({err})") from None
    return rule


def load_file_rules(path: Path, cats: Categories, source: str = "default") -> list[Rule]:
    """Rules from a YAML file: `rules:` is a list of {match: text | regex: pattern, category, direction}."""
    if not path.exists():
        return []
    return load_text_rules(path.read_text(encoding="utf-8"), path.name, cats, source)


def local_rules(cats: Categories) -> list[Rule]:
    """The personal rules: the signed-in account's own (its settings), else rules.local.yaml's."""
    if account_settings.active():
        text = account_settings.get(account_settings.LOCAL_RULES) or ""
        return load_text_rules(text, "Your own rules", cats, source="local")
    return load_file_rules(local_rules_path(), cats, source="local")


def load_text_rules(text: str, name: str, cats: Categories, source: str = "default") -> list[Rule]:
    """Rules from YAML text, as load_file_rules reads a file; `name` says where in errors."""
    try:
        data = load_yaml(text) or {}
    except yaml.YAMLError as err:
        raise ValueError(f"{name} isn't valid YAML ({err}). Text with # or : needs quotes.") from None
    loaded = []
    for n, item in enumerate(data.get("rules") or [], start=1):
        where = f"{name}, rule {n}"
        if not isinstance(item, dict) or not ({"match", "regex"} & item.keys()) or "category" not in item:
            raise ValueError(f"{where}: needs `match:` (or `regex:`) and `category:`")
        kind: Match = "regex" if "regex" in item else "contains"
        rule = Rule(
            pattern=str(item["regex"] if kind == "regex" else item["match"]),
            category=str(item["category"]),
            match=kind,
            direction=str(item.get("direction", "any")),
            source=source,
        )
        loaded.append(_check(rule, cats, where))
    return loaded


def load_rules(conn: sqlite3.Connection, cats: Categories) -> list[Rule]:
    remembered = [
        _check(
            Rule(r["pattern"], r["category"], "regex" if r["match_type"] == "regex" else "contains",
                 r["direction"], source="remembered", id=r["id"]),
            cats,
            f"remembered rule {r['pattern']!r}",
        )
        for r in db.list_rules(conn)
    ]
    return (
        remembered
        + local_rules(cats)
        + load_file_rules(DEFAULT_RULES_PATH, cats, source="default")
    )


def first_match(rules: list[Rule], description: str, amount_cents: int) -> Rule | None:
    text = normalize_description(description)
    return next((r for r in rules if r.matches_text(text, amount_cents)), None)


def investing_returns(rules: list[Rule], cats: Categories) -> Callable[[str, int], bool]:
    """Recognizes money coming back from where you invest, for the Portfolio's deposits: a
    description that an Investing rule's pattern matches, in either direction (rules.yaml's
    EDWARD JONES rule is for money out; money coming in from there is filed as a Transfer)."""
    sources = [replace(r, direction="any") for r in rules if r.category in cats.investing]
    return lambda description, cents: first_match(sources, description, cents) is not None


def count_matches(rule: Rule, df: pd.DataFrame) -> int:
    return sum(rule.matches(d, int(a)) for d, a in zip(df["raw_description"], df["amount_cents"]))


def apply_rules(conn: sqlite3.Connection, rules: list[Rule], cats: Categories, ids: list[str] | None = None) -> int:
    """Re-check these rows (all rows when ids is None). Returns how many changed category.

    Doesn't commit: callers wrap it in `with conn:`.
    """
    columns = ("id, amount_cents, raw_description, category, category_source, transfer_source,"
               " plaid_category, plaid_confidence")
    if ids is None:
        rows = conn.execute(f"SELECT {columns} FROM transactions").fetchall()
    else:
        rows = transfers.fetch_rows(conn, columns, ids)
    conn.executemany("UPDATE transactions SET rules_checked = 1 WHERE id = ?", [(r["id"],) for r in rows])

    changed, recheck, released = 0, [], []
    for row in rows:
        if row["category_source"] not in (None, "rule", "plaid"):
            continue  # the user (or, later, Claude) decided this one; a rule or Plaid's category may change
        rule = first_match(rules, row["raw_description"], row["amount_cents"])
        mapped = plaid_categories.category_for(row["plaid_category"], row["plaid_confidence"])
        if rule:
            new = (rule.category, "rule")
        elif mapped:
            new = (mapped, "plaid")  # no rule, and Plaid is sure: never a transfer category
        else:
            new = (None, None)
        if (row["category"], row["category_source"]) == new:
            continue
        conn.execute("UPDATE transactions SET category = ?, category_source = ? WHERE id = ?", (*new, row["id"]))
        changed += 1

        # The transfer flag follows the rule, unless the user ticked or unticked it.
        if row["transfer_source"] == "user":
            continue
        released += transfers.release_partners(conn, [row["id"]])
        if rule and rule.category in cats.transfer:
            conn.execute(
                "UPDATE transactions SET is_transfer = 1, transfer_source = 'pattern', transfer_pair = NULL WHERE id = ?",
                (row["id"],),
            )
        else:
            conn.execute(
                "UPDATE transactions SET is_transfer = 0, transfer_source = NULL, transfer_pair = NULL WHERE id = ?",
                (row["id"],),
            )
            if new == (None, None):
                recheck.append(row["id"])  # no category any more: let the pattern and pairing decide again
    transfers.flag_rows(conn, recheck + released)
    return changed


def fingerprint(rules: list[Rule]) -> str:
    key = json.dumps([ENGINE_VERSION] + [[r.pattern, r.category, r.match, r.direction] for r in rules])
    return hashlib.sha1(key.encode("utf-8")).hexdigest()


def ensure_applied(conn: sqlite3.Connection, cats: Categories) -> int:
    """Bring categories up to date: every row if the rules changed, else only unchecked rows."""
    rules = load_rules(conn, cats)
    current = fingerprint(rules)
    with conn:
        if db.get_meta(conn, "rules_fingerprint") == current:
            ids = [r[0] for r in conn.execute("SELECT id FROM transactions WHERE rules_checked = 0")]
            changed = apply_rules(conn, rules, cats, ids) if ids else 0
        else:
            changed = apply_rules(conn, rules, cats)
            db.set_meta(conn, "rules_fingerprint", current)
    return changed


def ensure_applied_or_error(conn: sqlite3.Connection, cats: Categories) -> str | None:
    """For pages: apply the rules, or return a message saying which rule is broken."""
    try:
        ensure_applied(conn, cats)
    except ValueError as err:
        return f"Category rules weren't applied: {err}"
    return None


def suggest_pattern(description: str) -> str:
    """The merchant part of a Wells Fargo description, as a starting point for a remembered rule."""
    raw = description.strip()
    card = re.search(r"AUTHORIZED ON\s+\d\d/\d\d\s+(.*)", raw, re.IGNORECASE)
    if card:
        merchant = re.split(r"\s{2,}", card.group(1).strip())[0]
        merchant = re.split(r"\s+CARD\s+\d", merchant, flags=re.IGNORECASE)[0]
        return _drop_store_numbers(normalize_description(merchant))
    text = normalize_description(raw)
    for pattern in (r"^(ZELLE (?:FROM|TO) .+?) ON \d\d/\d\d", r"^(ONLINE TRANSFER (?:FROM|TO) .+?) REF\b"):
        found = re.match(pattern, text)
        if found:
            return found.group(1)
    first = normalize_description(re.split(r"\s{2,}", raw)[0])
    return _drop_store_numbers(re.sub(r"\s+(PURCHASE|FUNDING)$", "", first))


def _drop_store_numbers(name: str) -> str:
    """"SAFEWAY #1490" → "SAFEWAY", "TARGET T-2795" → "TARGET": one merchant, every location.

    Only whole words go: "#1490", a run of 3+ digits, or a letter-dash-number store code.
    Digits inside a name stay (7-ELEVEN, 76, 24 HOUR FITNESS, 1040.COM).
    """
    cleaned = re.sub(r"\s*#\s*\d+", "", name)
    cleaned = re.sub(r"(?<!\S)(\d{3,}|[A-Z]-\d+)(?!\S)", "", cleaned)
    cleaned = re.sub(r"\s+PPD ID:?\s*$", "", " ".join(cleaned.split()))  # ACH "PPD ID: <company id>"
    return cleaned or name
