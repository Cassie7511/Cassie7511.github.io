"""Monthly income / housing (rent & utilities) / spending / investing / net, in integer cents, and
the money, date and month formats every page shares."""

from __future__ import annotations

from datetime import date
from typing import Literal

import pandas as pd

from money.categories import Categories

Kind = Literal["income", "housing", "spending", "investing", "excluded"]
COLUMNS = ["income", "housing", "spending", "investing", "net"]


REFUND_PATTERNS = ("PURCHASE RETURN", "REFUND")


def looks_like_refund(account_type: str | None, description: str | None) -> bool:
    """For an uncategorized credit: is it money back rather than income?

    On a credit card, anything coming in that isn't a payment (payments are transfers) is a
    refund or statement credit. Elsewhere, Wells Fargo labels card refunds "PURCHASE RETURN".
    """
    if account_type == "credit":
        return True
    return any(p in (description or "").upper() for p in REFUND_PATTERNS)


def classify(
    amount_cents: int, category: str | None, is_transfer: bool, cats: Categories, refund: bool = False
) -> Kind:
    if category in cats.investing:
        return "investing"
    if is_transfer or category in cats.transfer:
        return "excluded"
    if category in cats.housing:
        # Rent and utilities out, roommates' shares in: the net is your share of housing.
        return "housing"
    if category in cats.income or (category is None and amount_cents > 0 and not refund):
        return "income"
    # Spending, including refunds: a positive amount here lowers spending.
    return "spending"


def classify_rows(df: pd.DataFrame, cats: Categories) -> list[Kind]:
    """`classify` for every row of a transactions frame, in order. The tiles and money/analytics.py
    both start here, so their numbers always agree."""
    n = len(df)
    account_types = df["account_type"] if "account_type" in df else [None] * n
    descriptions = df["raw_description"] if "raw_description" in df else [None] * n
    return [
        classify(
            int(amount),
            None if pd.isna(category) else category,
            bool(transfer),
            cats,
            refund=looks_like_refund(account_type, description),
        )
        for amount, category, transfer, account_type, description in zip(
            df["amount_cents"], df["category"], df["is_transfer"], account_types, descriptions
        )
    ]


def month_totals(df: pd.DataFrame, cats: Categories) -> pd.DataFrame:
    """One row per month ("YYYY-MM", ascending). Net = income − housing − spending; investing is shown beside it."""
    if df.empty:
        return pd.DataFrame(
            {c: pd.Series(dtype="int64") for c in COLUMNS},
            index=pd.Index([], name="month", dtype=object),
        )
    work = pd.DataFrame(
        {
            "month": df["date"].dt.strftime("%Y-%m"),
            "kind": classify_rows(df, cats),
            "amount": df["amount_cents"].astype("int64"),
        }
    )
    out = pd.DataFrame(index=pd.Index(sorted(work["month"].unique()), name="month"))
    for kind, sign in (("income", 1), ("housing", -1), ("spending", -1), ("investing", -1)):
        sums = work[work["kind"] == kind].groupby("month")["amount"].sum() * sign
        out[kind] = sums.reindex(out.index, fill_value=0).astype("int64")
    out["net"] = out["income"] - out["housing"] - out["spending"]
    return out


def month_range(end_month: str | pd.Period, n: int) -> list[str]:
    """The n months ending at end_month, oldest first."""
    end = pd.Period(end_month, freq="M")
    return [str(end - i) for i in range(n - 1, -1, -1)]


def last_n_months(totals: pd.DataFrame, end_month: str, n: int) -> pd.DataFrame:
    """Exactly n rows ending at end_month; months without transactions are zeros."""
    months = pd.Index(month_range(end_month, n), name="month")
    return totals.reindex(months, fill_value=0).astype("int64")


# The Overview's "Show" setting: how many months the tiles add up (None = all time).
PERIODS: dict[str, int | None] = {"Month": 1, "3 months": 3, "6 months": 6, "12 months": 12, "All time": None}


def period_window(totals: pd.DataFrame, months: int | None, end_month: str) -> pd.DataFrame:
    """The months a period covers, ending at end_month. All time starts at the first month with data."""
    if months is None:
        first = totals.index.min() if len(totals) else end_month
        months = (pd.Period(end_month, freq="M") - pd.Period(first, freq="M")).n + 1
    return last_n_months(totals, end_month, max(months, 1))


def period_sum(window: pd.DataFrame) -> pd.Series:
    return window.sum().astype("int64")


def active_months(totals: pd.DataFrame, months: list[str]) -> list[str]:
    """The months on or after your first transaction."""
    if not len(totals):
        return []
    first = totals.index.min()
    return [m for m in months if m >= first]


def months_with_data(totals: pd.DataFrame, window: pd.DataFrame) -> int:
    """How many of the window's months fall on or after your first transaction, for monthly averages
    (at least 1). "12 months" with only two months imported should average over 2, not 12."""
    return max(1, len(active_months(totals, list(window.index))))


# --- formats -------------------------------------------------------------------------------------


def fmt_money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    whole, part = divmod(abs(int(cents)), 100)
    return f"{sign}${whole:,}.{part:02d}"


def fmt_signed(cents: int) -> str:
    """+$250.00, -$100.00, $0.00: a gain or a loss."""
    return f"+{fmt_money(cents)}" if cents > 0 else fmt_money(cents)


def fmt_day(day: date | str) -> str:
    """Nov 3, 2026. Takes a date or an ISO "2026-11-03"."""
    if isinstance(day, str):
        day = date.fromisoformat(day)
    return f"{day:%b} {day.day}, {day.year}"


def month_label(month: str) -> str:
    """"2026-11" → "November 2026"."""
    return pd.Period(month, freq="M").strftime("%B %Y")


def short_month(month: str) -> str:
    """"2026-11" → "Nov 2026"."""
    return pd.Period(month, freq="M").strftime("%b %Y")


def span(months: list[str]) -> str:
    """"Nov 2026", or "Sep 2026 to Nov 2026"."""
    first, last = short_month(months[0]), short_month(months[-1])
    return first if len(months) == 1 else f"{first} to {last}"
