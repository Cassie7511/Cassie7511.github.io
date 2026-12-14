"""Transactions page logic, kept out of the page so it can be tested: filters and edit diffing."""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd

from money.analytics import merchant_name
from money.categories import UNCATEGORIZED

EDITOR_COLUMNS = ["date", "account", "merchant", "description", "amount", "category", "is_transfer"]


@dataclass
class Filters:
    month: str | None = None  # "YYYY-MM"; None = all months
    accounts: list[str] = field(default_factory=list)  # empty = all
    categories: list[str] = field(default_factory=list)  # empty = all; may include UNCATEGORIZED
    search: str = ""
    show_transfers: bool = True


def filter_transactions(df: pd.DataFrame, f: Filters) -> pd.DataFrame:
    out = df
    if f.month:
        out = out[out["date"].dt.strftime("%Y-%m") == f.month]
    if f.accounts:
        out = out[out["account"].isin(f.accounts)]
    if f.categories:
        mask = out["category"].isin([c for c in f.categories if c != UNCATEGORIZED])
        if UNCATEGORIZED in f.categories:
            mask = mask | out["category"].isna()
        out = out[mask]
    if f.search.strip():
        shown = out["raw_description"].str.split().str.join(" ")  # as the table shows it, padding squeezed
        out = out[shown.str.contains(" ".join(f.search.split()), case=False, regex=False)]
    if not f.show_transfers:
        out = out[~out["is_transfer"]]
    return out


def _category_or_none(value) -> str | None:
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return None
    return value


def editor_frame(df: pd.DataFrame) -> pd.DataFrame:
    """What st.data_editor shows: one row per transaction, indexed by id, amounts in dollars.

    Merchant is the name the Overview uses. Description is the bank's text with its runs of
    padding spaces squeezed to one, so the shop's name isn't pushed out of view.
    """
    merchants = df["merchant"] if "merchant" in df else [None] * len(df)
    frame = pd.DataFrame(
        {
            "date": list(df["date"].dt.date),
            "account": list(df["account"]),
            "merchant": [merchant_name(m, d) for m, d in zip(merchants, df["raw_description"])],
            "description": [" ".join(str(d).split()) for d in df["raw_description"]],
            "amount": [int(c) / 100 for c in df["amount_cents"]],
            # object dtype keeps None (pandas 3 would turn it into NaN in a str column)
            "category": pd.Series([_category_or_none(c) for c in df["category"]], dtype=object),
            "is_transfer": [bool(t) for t in df["is_transfer"]],
        },
        columns=EDITOR_COLUMNS,
    )
    frame.index = pd.Index(list(df["id"]), name="id")
    return frame


def diff_edits(before: pd.DataFrame, after: pd.DataFrame) -> tuple[dict[str, str | None], dict[str, bool]]:
    """(category changes, transfer changes), keyed by transaction id."""
    categories: dict[str, str | None] = {}
    transfers: dict[str, bool] = {}
    for txn in after.index:
        old, new = _category_or_none(before.at[txn, "category"]), _category_or_none(after.at[txn, "category"])
        if new != old:
            categories[txn] = new
        if bool(after.at[txn, "is_transfer"]) != bool(before.at[txn, "is_transfer"]):
            transfers[txn] = bool(after.at[txn, "is_transfer"])
    return categories, transfers
