"""What the investment accounts hold, for the pages: a summary box (value, day's gain, total gain,
cash, positions) and one small tile per position, on the Accounts card (Holdings) and under the
Portfolio's chart. Pure functions over db.latest_holdings' frames; nothing here reads the database
or calls Streamlit (boxes_html builds the boxes' HTML with money/theme.py; the pages show it).

- Positions: the same security across accounts is one position (by ticker when there is one, else
  by Plaid's security id; cash is labelled Cash, not Plaid's CUR:USD), its value, quantity, cost basis and day's change added up. A cost basis
  is known for the position only when every part of it has one.
- Day's change: quantity × (today's price − the previous snapshot's price), for a security in both
  of its account's snapshots with a price in each. So money added or taken out isn't counted as a
  gain, as a trading app counts it. Cash and anything new that day have none. Without a previous
  snapshot, there's no day's change at all.
- Total gain: value less cost basis, over the positions whose cost basis is known; its percent is
  of that cost basis.
- "Not itemized": Plaid's holdings don't always add up to the account's value (cash in transit,
  rounding, a position it doesn't list). The card adds the difference as a tile of its own, so the
  tiles add up to the value on the card, which stays the figure net worth uses.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pandas as pd

from money import theme
from money.totals import fmt_day, fmt_money, fmt_signed

CASH = "cash"  # Plaid's security type for cash
NOT_ITEMIZED = "Not itemized"
ITEMIZE_TOLERANCE_CENTS = 100  # a gap under $1 is rounding, not worth a tile
POSITION_COLUMNS = ["label", "name", "security_type", "qty", "price", "value_cents", "cost_basis_cents",
                    "day_change_cents", "share"]


@dataclass(frozen=True)
class Change:
    """A gain or loss: cents, and its share of what it's measured against (None when that's 0)."""

    cents: int
    ratio: float | None

    @property
    def direction(self) -> str | None:
        return "up" if self.cents > 0 else "down" if self.cents < 0 else None

    def text(self) -> str:
        ratio = f" ({self.ratio:+.2%})" if self.ratio is not None else ""
        return f"{fmt_signed(self.cents)}{ratio}"


@dataclass(frozen=True)
class Summary:
    value_cents: int
    day: Change | None  # None without a previous snapshot
    total: Change | None  # None when no position has a cost basis
    cash_cents: int
    positions: int


def as_of_text(h: pd.DataFrame) -> str:
    """"as of Nov 30, 2026", or "as of Nov 28, 2026 to Nov 30, 2026" when accounts' snapshots differ."""
    days = sorted({date.fromisoformat(d) for d in h["as_of"]})
    if len(days) == 1:
        return f"as of {fmt_day(days[0])}"
    return f"as of {fmt_day(days[0])} to {fmt_day(days[-1])}"


def source_line(h: pd.DataFrame) -> str:
    """The line under the holdings: "As of Nov 30, 2026 · from Plaid"."""
    text = as_of_text(h)
    return f"{text[0].upper()}{text[1:]} · from Plaid"


def day_changes(h: pd.DataFrame, previous: pd.DataFrame) -> list[int | None]:
    """Each row's day's change in cents (None where there's none to work out): quantity × (price −
    the same account's same security's price in `previous`)."""
    before = {(a, k): p for a, k, p in zip(previous["account_id"], previous["security_key"], previous["price"])}
    out: list[int | None] = []
    for account, key, kind, qty, price in zip(h["account_id"], h["security_key"], h["security_type"], h["qty"],
                                              h["price"]):
        was = before.get((account, key))
        if kind == CASH or _missing(was) or _missing(price) or _missing(qty):
            out.append(None)
        else:
            out.append(_round_cents(Decimal(str(qty)) * (Decimal(str(price)) - Decimal(str(was))) * 100))
    return out


def positions(h: pd.DataFrame, previous: pd.DataFrame | None = None) -> pd.DataFrame:
    """One row per position (POSITION_COLUMNS), largest first: the same security across accounts
    added up. `share` is of everything in `h`; price is the value per unit (one account's price
    when its quantity is unknown); day_change_cents is None without `previous`, or for a position
    none of whose parts has one."""
    if h.empty:
        return pd.DataFrame({c: [] for c in POSITION_COLUMNS})
    days = day_changes(h, previous) if previous is not None else [None] * len(h)
    rows = h.assign(
        key=[s if _named(s) else k for s, k in zip(h["symbol"], h["security_key"])],
        label=["Cash" if k == CASH else s if _named(s) else n for s, n, k in zip(h["symbol"], h["name"],
                                                                                   h["security_type"])],
        day=pd.Series(days, index=h.index, dtype=object),
    )
    total = int(h["value_cents"].sum())
    out = []
    for _, part in rows.groupby("key", sort=False):
        value = int(part["value_cents"].sum())
        qty = None if part["qty"].isna().any() else float(part["qty"].sum())
        basis = None if part["cost_basis_cents"].isna().any() else int(part["cost_basis_cents"].sum())
        known_days = [int(d) for d in part["day"] if d is not None]
        price = value / 100 / qty if qty else part["price"].iloc[0]
        out.append({
            "label": part["label"].iloc[0],
            "name": part["name"].iloc[0],
            "security_type": part["security_type"].iloc[0],
            "qty": qty,
            "price": None if _missing(price) else float(price),
            "value_cents": value,
            "cost_basis_cents": basis,
            "day_change_cents": sum(known_days) if known_days else None,
            "share": value / total if total > 0 else 0.0,
        })
    # Plain None where a value is unknown (pandas would make it NaN in a number column).
    df = pd.DataFrame({c: pd.Series([row[c] for row in out], dtype=object) for c in POSITION_COLUMNS})
    df["value_cents"] = df["value_cents"].astype("int64")
    df["share"] = df["share"].astype("float64")
    return df.sort_values(["value_cents", "label"], ascending=[False, True], kind="stable").reset_index(drop=True)


def summary(p: pd.DataFrame, value_cents: int | None = None) -> Summary:
    """The summary box for positions(): their value (or `value_cents`, the account's own value, when
    given), the day's change, the total gain over positions with a cost basis, cash, and how many."""
    held = int(p["value_cents"].sum())
    days = [int(d) for d in p["day_change_cents"] if not _missing(d)]
    day = None
    if days:
        cents = sum(days)
        start = held - cents
        day = Change(cents, cents / start if start else None)
    known = [(int(v), int(b)) for v, b in zip(p["value_cents"], p["cost_basis_cents"]) if not _missing(b)]
    total = None
    if known:
        basis = sum(b for _, b in known)
        cents = sum(v for v, _ in known) - basis
        total = Change(cents, cents / basis if basis else None)
    cash = int(p.loc[p["security_type"] == CASH, "value_cents"].sum())
    return Summary(held if value_cents is None else int(value_cents), day, total, cash, len(p))


def gain(row) -> Change | None:
    """A position's total gain, when its cost basis is known."""
    if _missing(row["cost_basis_cents"]):
        return None
    basis = int(row["cost_basis_cents"])
    cents = int(row["value_cents"]) - basis
    return Change(cents, cents / basis if basis else None)


def day_change(row) -> Change | None:
    """A position's change since the previous snapshot, when there is one."""
    if _missing(row["day_change_cents"]):
        return None
    cents = int(row["day_change_cents"])
    start = int(row["value_cents"]) - cents
    return Change(cents, cents / start if start else None)


def not_itemized_cents(h: pd.DataFrame, value_cents: int | None) -> int | None:
    """The account's value less what its holdings add up to, when that's at least a dollar either
    way; None otherwise (or when there's no value for the holdings' day to compare with)."""
    if value_cents is None:
        return None
    gap = int(value_cents) - int(h["value_cents"].sum())
    return gap if abs(gap) >= ITEMIZE_TOLERANCE_CENTS else None


def quantity_line(row) -> str:
    """"16.7293 sh @ $290.00"; cash and unknowns say less."""
    if row["security_type"] == CASH or _missing(row["qty"]):
        return ""
    qty = f"{row['qty']:,.4f}".rstrip("0").rstrip(".")
    return f"{qty} sh @ {price_text(row['price'])}" if not _missing(row["price"]) else f"{qty} sh"


def price_text(price) -> str:
    """Dollars and cents, half up through the price's decimal text (250.125 is $250.13, which a
    float's own formatting would round down)."""
    if _missing(price):
        return ""
    return f"${Decimal(str(price)).quantize(Decimal('0.01'), ROUND_HALF_UP):,}"


def boxes_html(p: pd.DataFrame, s: Summary, not_itemized: int | None = None,
               extra_rows: Sequence[tuple[str, str, str | None]] = ()) -> str:
    """The summary box, then a tile per position, largest first, then a muted Not itemized tile when
    the holdings don't add up to the account's value (its share is of that value). `extra_rows`
    (label, amount, direction) go in the summary after the gains: the Portfolio's change over its
    range, deposits and market."""
    rows: list[tuple[str, str, str | None]] = [("Value", fmt_money(s.value_cents), None)]
    if s.day is not None:
        rows.append(("Day's gain", s.day.text(), s.day.direction))
    if s.total is not None:
        rows.append(("Total gain", s.total.text(), s.total.direction))
    rows += list(extra_rows)
    rows += [("Cash", fmt_money(s.cash_cents), None), ("Positions", str(s.positions), None)]
    whole = s.value_cents
    tiles = []
    for _, row in p.iterrows():
        day, total = day_change(row), gain(row)
        changes = []
        if day is not None:
            changes.append((f"{day.text()} today", day.direction))
        if total is not None:
            changes.append((f"{total.text()} total", total.direction))
        share = int(row["value_cents"]) / whole if whole > 0 else 0.0
        tiles.append(theme.holding_tile_html(
            str(row["label"]), str(row["name"] or ""), fmt_money(int(row["value_cents"])), f"{share:.1%}",
            changes, quantity_line(row), edge=day.direction if day else None))
    if not_itemized is not None:
        share = not_itemized / whole if whole > 0 else 0.0
        tiles.append(theme.holding_tile_html(
            NOT_ITEMIZED, "The value Plaid doesn't list by holding", fmt_money(not_itemized), f"{share:.1%}",
            muted=True))
    return theme.holdings_html(theme.holdings_summary_html(rows), theme.holding_grid_html(tiles))


def _named(symbol) -> bool:
    return isinstance(symbol, str) and bool(symbol)


def _missing(value) -> bool:
    return value is None or (not isinstance(value, str) and pd.isna(value))


def _round_cents(cents: Decimal) -> int:
    return int(cents.quantize(Decimal("1"), ROUND_HALF_UP))
