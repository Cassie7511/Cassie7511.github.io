"""What the investment accounts hold, for the pages: the Accounts card's Holdings table and the
Portfolio's Allocation and Top holdings. Pure functions over db.latest_holdings' frame; nothing
here reads the database or draws.

- Asset classes: Plaid's security type, grouped (ASSET_CLASS): equity is Stocks; ETFs and mutual
  funds are Funds; fixed income is Bonds; cash is Cash; anything else (derivatives, crypto, a type
  Plaid adds later, none) is Other. Each class has a fixed breakdown slot, so its colour follows
  the class, never its rank (money/charts.py's slot_style); Other is the muted gray.
- Top holdings add the same security across accounts: by ticker when there is one, else by Plaid's
  security id.
- "Not itemized": Plaid's holdings don't always add up to the account's value (cash in transit,
  rounding, a position it doesn't list). The card shows the difference as its own row, so the
  table adds up to the value on the card, which stays the figure net worth uses.
"""

from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal

import pandas as pd

from money import analytics
from money.totals import fmt_day, fmt_money, fmt_signed

STOCKS, FUNDS, BONDS, CASH, OTHER = "Stocks", "Funds", "Bonds", "Cash", "Other"
ASSET_CLASS = {"equity": STOCKS, "etf": FUNDS, "mutual fund": FUNDS, "fixed income": BONDS, "cash": CASH}
CLASS_SLOTS = {STOCKS: 0, FUNDS: 1, BONDS: 2, CASH: 3, OTHER: analytics.OTHER_SLOT}
TYPE_LABELS = {  # Plaid's type as the Holdings table names it
    "equity": "Stock", "etf": "ETF", "mutual fund": "Mutual fund", "fixed income": "Bond", "cash": "Cash",
    "derivative": "Derivative", "cryptocurrency": "Crypto", "other": "Other",
}
TOP_N = 5  # positions in Top holdings
NOT_ITEMIZED = "Not itemized"
ITEMIZE_TOLERANCE_CENTS = 100  # a gap under $1 is rounding, not worth a row


def asset_class(security_type: str | None) -> str:
    return ASSET_CLASS.get(security_type or "", OTHER)


def type_label(security_type: str | None) -> str:
    if not security_type:
        return ""
    return TYPE_LABELS.get(security_type, security_type.capitalize())


def as_of_text(h: pd.DataFrame) -> str:
    """"as of Nov 30, 2026", or "as of Nov 28 to Nov 30, 2026"-style when accounts' snapshots differ."""
    days = sorted({date.fromisoformat(d) for d in h["as_of"]})
    if len(days) == 1:
        return f"as of {fmt_day(days[0])}"
    return f"as of {fmt_day(days[0])} to {fmt_day(days[-1])}"


def source_line(h: pd.DataFrame) -> str:
    """The line under a holdings table: "As of Nov 30, 2026 · from Plaid"."""
    text = as_of_text(h)
    return f"{text[0].upper()}{text[1:]} · from Plaid"


def allocation(h: pd.DataFrame) -> analytics.Breakdown:
    """The holdings' value by asset class, biggest first, Other last."""
    by_class: dict[str, int] = {}
    held: dict[str, list[str]] = {}
    for security_type, value, label in zip(h["security_type"], h["value_cents"], _labels(h)):
        cls = asset_class(security_type)
        by_class[cls] = by_class.get(cls, 0) + int(value)
        held.setdefault(cls, []).append(label)
    parts = pd.DataFrame(
        [{"label": cls, "amount_cents": cents, "slot": CLASS_SLOTS[cls], "detail": _listing(held[cls])}
         for cls, cents in by_class.items() if cents > 0]
    )
    if not parts.empty:
        parts["is_other"] = parts["label"] == OTHER
        parts = parts.sort_values(["is_other", "amount_cents", "label"], ascending=[True, False, True],
                                  kind="stable").drop(columns="is_other")
    return analytics.make_breakdown("Allocation", parts, "held", "No holdings yet.")


def top_holdings(h: pd.DataFrame, n: int = TOP_N) -> pd.DataFrame:
    """The n largest positions, the same security across accounts added up: label (ticker, else
    name), name, value_cents (int64) and share of everything held (0..1)."""
    if h.empty:
        return pd.DataFrame({"label": [], "name": [], "value_cents": pd.Series(dtype="int64"), "share": []})
    rows = h.assign(
        key=[s if isinstance(s, str) and s else k for s, k in zip(h["symbol"], h["security_key"])],
        label=_labels(h),
    )
    grouped = rows.groupby("key", sort=False).agg(label=("label", "first"), name=("name", "first"),
                                                  value_cents=("value_cents", "sum"))
    total = int(h["value_cents"].sum())
    grouped = grouped.sort_values(["value_cents", "label"], ascending=[False, True], kind="stable").head(n)
    grouped["value_cents"] = grouped["value_cents"].astype("int64")
    grouped["share"] = [int(v) / total if total > 0 else 0.0 for v in grouped["value_cents"]]
    return grouped.reset_index(drop=True)[["label", "name", "value_cents", "share"]]


def not_itemized_cents(h: pd.DataFrame, value_cents: int | None) -> int | None:
    """The account's value less what its holdings add up to, when that's at least a dollar either
    way; None otherwise (or when there's no value for the holdings' day to compare with)."""
    if value_cents is None:
        return None
    gap = int(value_cents) - int(h["value_cents"].sum())
    return gap if abs(gap) >= ITEMIZE_TOLERANCE_CENTS else None


def table(h: pd.DataFrame, value_cents: int | None = None) -> pd.DataFrame:
    """One account's holdings as the card shows them, largest first: Symbol, Name, Type, Quantity,
    Price, Value, Share and Gain/loss (blank without a cost basis), then a Not itemized row when the
    holdings don't add up to `value_cents`. Share is of `value_cents` when given, else of the total."""
    rows = h.sort_values(["value_cents", "name"], ascending=[False, True], kind="stable")
    gap = not_itemized_cents(h, value_cents)
    whole = int(value_cents) if value_cents is not None else int(h["value_cents"].sum())

    def share(cents: int) -> str:
        return f"{cents / whole:.1%}" if whole > 0 else ""

    out = [
        {
            "Symbol": symbol if isinstance(symbol, str) else "",
            "Name": name,
            "Type": type_label(kind),
            "Quantity": _quantity(qty),
            "Price": _price(price),
            "Value": fmt_money(int(value)),
            "Share": share(int(value)),
            "Gain/loss": "" if pd.isna(basis) else fmt_signed(int(value) - int(basis)),
        }
        for symbol, name, kind, qty, price, value, basis in zip(
            rows["symbol"], rows["name"], rows["security_type"], rows["qty"], rows["price"], rows["value_cents"],
            rows["cost_basis_cents"])
    ]
    if gap is not None:
        out.append({"Symbol": "", "Name": NOT_ITEMIZED, "Type": "", "Quantity": "", "Price": "",
                    "Value": fmt_money(gap), "Share": share(gap), "Gain/loss": ""})
    return pd.DataFrame(out, columns=["Symbol", "Name", "Type", "Quantity", "Price", "Value", "Share", "Gain/loss"])


def _labels(h: pd.DataFrame) -> list[str]:
    return [s if isinstance(s, str) and s else n for s, n in zip(h["symbol"], h["name"])]


def _listing(labels: list[str], limit: int = 3) -> str:
    return ", ".join(labels) if len(labels) <= limit else f"{', '.join(labels[:limit])} and {len(labels) - limit} more"


def _quantity(qty) -> str:
    if qty is None or pd.isna(qty):
        return ""
    return f"{qty:,.4f}".rstrip("0").rstrip(".")



def _price(price) -> str:
    """Dollars and cents, half up through the price's decimal text (250.125 is $250.13, which a
    float's own formatting would round down)."""
    if price is None or pd.isna(price):
        return ""
    return f"${Decimal(str(price)).quantize(Decimal('0.01'), ROUND_HALF_UP):,}"
