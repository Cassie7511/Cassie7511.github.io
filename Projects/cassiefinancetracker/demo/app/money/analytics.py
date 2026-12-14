"""Overview analytics: what a period's money was made of, and how it moved.

Every function starts from `classified`, which tags each transaction with the kind the tiles use
(money.totals.classify_rows): refunds lower spending, transfers and deposits are left out, and rent
& utilities nets what roommates paid back. So each breakdown adds up to the tile above it.

Money is integer cents. `months` is a list of "YYYY-MM" strings: the window the Overview's "Show"
setting covers (money.totals.period_window(...).index), or the longer chart window.

Identity slots. Every breakdown row carries a `slot`, a stable index that money/charts.py turns
into a color, so an entity keeps its color whatever the period, and a filter never repaints it:
  categories  their order in categories.yaml (spending categories only), Uncategorized after them
  merchants   the slot of their main category, so a merchant wears its category's color
  income      the order sources first appear in your whole history
  accounts    the order the accounts were added
  housing     fixed: one per housing category, then the roommates' paybacks
  Other       -1: the folded tail, which always includes the category named Other
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import pandas as pd

from money.categories import UNCATEGORIZED, Categories
from money.rules import suggest_pattern
from money.totals import active_months, classify_rows, fmt_money, month_range

TOP_N = 6  # named rows in a breakdown; the rest fold into Other
OTHER = "Other"
OTHER_SLOT = -1
PAYBACK = "Roommates paid back"
# Slots index theme.CATEGORICAL (7 and up add a hatch; see money/charts.py). Rent takes sky (slot
# 5), the Rent & utilities color itself; utilities take peach (slot 3): sky, peach and pinkDim are
# the best-separated trio without yellow (dataviz validator, all pairs). Paybacks are pinkDim with
# a hatch (13): money that wasn't your share.
HOUSING_SLOTS = (5, 3, 4, 0, 1)
PAYBACK_SLOT = 13

TX_COLUMNS = ["date", "month", "account_id", "account", "kind", "category", "merchant", "amount_cents"]
ROW_COLUMNS = ["label", "amount_cents", "share", "slot", "detail"]


# --- classifying -------------------------------------------------------------------------------


# Delivery apps and marketplaces put the shop after a "*" (DOORDASH*THAI BASIL), or an order code
# (AMAZON MKTPL*ZA1B2C3). The app is where the money went, so all its orders are one merchant.
# First match wins. Only here, not in rules.suggest_pattern: a remembered "DOORDASH" rule would
# also catch DOORDASHDASHPASS, the subscription.
PLATFORMS = (
    (r"^AMAZON PRIME\b", "AMAZON PRIME"),
    (r"^(AMAZON|AMZN)\b", "AMAZON"),
    (r"^DOORDASH\s*\*", "DOORDASH"),
    (r"^UBER\s*\*?\s*EATS\b", "UBER EATS"),
    (r"^UBER\s*\*", "UBER"),
    (r"^LYFT\s*\*", "LYFT"),
    (r"^GRUBHUB\s*\*", "GRUBHUB"),
    (r"^INSTACART\s*\*", "INSTACART"),
)
# Card processors put themselves first; the shop's name follows (TST* LITTLE FIG CAFE).
PROCESSOR_PREFIX = r"^(TST|SQ|PAYPAL)\s*\*\s*"


def merchant_name(merchant: object, description: object) -> str:
    """The merchant column when it's set (a later phase fills it), else the merchant part of the
    Wells Fargo description (rules.suggest_pattern), with app orders grouped under the app and card
    processors' prefixes dropped."""
    if isinstance(merchant, str) and merchant.strip():
        return merchant.strip()
    text = description if isinstance(description, str) else ""
    name = suggest_pattern(text) or text.strip()
    for pattern, platform in PLATFORMS:
        if re.match(pattern, name):
            return platform
    return re.sub(PROCESSOR_PREFIX, "", name) or name or "Unknown"


def classified(df: pd.DataFrame, cats: Categories) -> pd.DataFrame:
    """One row per transaction: date, month, account, kind (as the tiles count it), category
    (Uncategorized for none), merchant and amount_cents."""
    if df.empty:
        return pd.DataFrame(
            {
                "date": pd.Series(dtype="datetime64[ns]"),
                **{c: pd.Series(dtype=object) for c in TX_COLUMNS[1:-1]},
                "amount_cents": pd.Series(dtype="int64"),
            }
        )
    out = pd.DataFrame(
        {
            "date": pd.to_datetime(df["date"]).to_numpy(),
            "month": list(df["date"].dt.strftime("%Y-%m")),
            "account_id": list(df["account_id"]),
            "account": list(df["account"]),
            "kind": classify_rows(df, cats),
            "category": df["category"].fillna(UNCATEGORIZED).astype(str).to_numpy(),
            "merchant": [merchant_name(m, d) for m, d in zip(df["merchant"], df["raw_description"])],
            "amount_cents": list(df["amount_cents"]),
        }
    )
    out["amount_cents"] = out["amount_cents"].astype("int64")
    return out


def _spending(tx: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """Spending rows in these months, with `cost` = money out (a refund's cost is negative)."""
    rows = tx[(tx["kind"] == "spending") & tx["month"].isin(months)].copy()
    rows["cost"] = -rows["amount_cents"]
    return rows


def spending_categories(cats: Categories) -> list[str]:
    """Categories that count as spending, in categories.yaml order, then Uncategorized.
    The category named Other is left out: it always folds into the Other row."""
    grouped = cats.income | cats.housing | cats.transfer | cats.investing
    return [c for c in cats.names if c not in grouped and c != OTHER] + [UNCATEGORIZED]


def category_slots(cats: Categories, tx: pd.DataFrame) -> dict[str, int]:
    """Category -> slot. Categories missing from categories.yaml come after, alphabetically, then Other."""
    order = spending_categories(cats)
    if len(tx):
        seen = set(tx.loc[tx["kind"] == "spending", "category"])
        order += sorted(seen - set(order) - {OTHER})
    order.append(OTHER)  # a merchant whose main category is Other still needs a color
    return {c: i for i, c in enumerate(order)}


# --- breakdowns --------------------------------------------------------------------------------


@dataclass(frozen=True)
class Breakdown:
    """One whole split into parts. `rows` has ROW_COLUMNS; their amounts add up to total_cents."""

    name: str
    rows: pd.DataFrame
    total_cents: int
    total_label: str  # what the total is, under the donut's center figure: "spent", "earned", ...
    empty: str  # what to say when there's nothing to show
    caption: str | None = None

    @property
    def is_empty(self) -> bool:
        return not bool((self.rows["amount_cents"] > 0).any())


def _listing(labels: list[str], limit: int = 3) -> str:
    if len(labels) <= limit:
        return ", ".join(labels)
    return f"{', '.join(labels[:limit])} and {len(labels) - limit} more"


def fold_other(
    parts: pd.DataFrame, n: int = TOP_N, always_fold: frozenset[str] = frozenset(), noun: str | None = None
) -> pd.DataFrame:
    """The n biggest parts (positive amounts only), biggest first, then one Other row for the rest.

    Other is left out when the rest nets to zero. Its detail names what it holds. With a noun, its
    label counts them ("31 other merchants"): a long tail of small parts, not one big thing.
    """
    parts = parts.sort_values(["amount_cents", "label"], ascending=[False, True], kind="stable")
    named = parts[(parts["amount_cents"] > 0) & ~parts["label"].isin(always_fold)].head(n)
    rest = parts.drop(index=named.index)
    rows = named[["label", "amount_cents", "slot", "detail"]]
    rest_cents = int(rest["amount_cents"].sum())
    if len(rest) and rest_cents != 0:
        held = list(rest.loc[rest["amount_cents"] != 0, "label"])
        label = f"{len(held)} other {noun}{'' if len(held) == 1 else 's'}" if noun else OTHER
        other = pd.DataFrame([{"label": label, "amount_cents": rest_cents, "slot": OTHER_SLOT, "detail": _listing(held)}])
        rows = pd.concat([rows, other], ignore_index=True)
    return rows.reset_index(drop=True)


def _finish(name: str, rows: pd.DataFrame, total_label: str, empty: str, caption: str | None = None) -> Breakdown:
    if rows.empty:
        rows = pd.DataFrame(
            {"label": pd.Series(dtype=object), "amount_cents": pd.Series(dtype="int64"),
             "share": pd.Series(dtype="float64"), "slot": pd.Series(dtype="int64"), "detail": pd.Series(dtype=object)}
        )
        return Breakdown(name, rows, 0, total_label, empty, caption)
    rows = rows.reset_index(drop=True).copy()
    rows["amount_cents"] = rows["amount_cents"].astype("int64")
    rows["slot"] = rows["slot"].astype("int64")
    total = int(rows["amount_cents"].sum())
    rows["share"] = [int(a) / total if total > 0 else 0.0 for a in rows["amount_cents"]]
    return Breakdown(name, rows[ROW_COLUMNS], total, total_label, empty, caption)


def _main_category(spend: pd.DataFrame) -> dict[str, str]:
    """Merchant -> the category most of its spending went to."""
    by = spend.groupby(["merchant", "category"], as_index=False)["cost"].sum()
    by = by.sort_values(["cost", "category"], ascending=[False, True], kind="stable").drop_duplicates("merchant")
    return dict(zip(by["merchant"], by["category"]))


def _parts(labels, amounts, slots, details=None) -> pd.DataFrame:
    labels = list(labels)
    return pd.DataFrame(
        {"label": labels, "amount_cents": [int(a) for a in amounts], "slot": [int(s) for s in slots],
         "detail": list(details) if details is not None else [""] * len(labels)}
    )


def spending_by_category(tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    spend = _spending(tx, months)
    slots = category_slots(cats, tx)
    by = spend.groupby("category")["cost"].sum()
    parts = _parts(by.index, by.values, [slots[c] for c in by.index])
    return _finish("Spending by category", fold_other(parts, always_fold=frozenset({OTHER})), "spent", "No spending in this period.")


def spending_by_merchant(tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    spend = _spending(tx, months)
    slots = category_slots(cats, tx)
    main = _main_category(spend)
    by = spend.groupby("merchant")["cost"].sum()
    parts = _parts(by.index, by.values, [slots[main[m]] for m in by.index], [main[m] for m in by.index])
    return _finish("Spending by merchant", fold_other(parts, noun="merchant"), "spent", "No spending in this period.")


def income_by_source(tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    income = tx[tx["kind"] == "income"]
    first_seen = income.sort_values(["date", "merchant"], kind="stable")["merchant"].drop_duplicates()
    slots = {m: i for i, m in enumerate(first_seen)}
    by = income[income["month"].isin(months)].groupby("merchant")["amount_cents"].sum()
    parts = _parts(by.index, by.values, [slots[m] for m in by.index])
    return _finish("Income by source", fold_other(parts), "earned", "No income in this period.")


def housing_by_part(tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    """What you paid out for rent & utilities, split into your share of each and what roommates paid back.

    Your shares add up to the Rent & utilities tile; with the paybacks they add up to what you paid.
    """
    housing = tx[(tx["kind"] == "housing") & tx["month"].isin(months)]
    labels, amounts, slots = [], [], []
    for i, category in enumerate(c for c in cats.names if c in cats.housing):
        labels.append(f"Your {category.lower()}")
        amounts.append(-int(housing.loc[housing["category"] == category, "amount_cents"].sum()))
        slots.append(HOUSING_SLOTS[i % len(HOUSING_SLOTS)])
    your_share = sum(amounts)
    payback = int(housing.loc[housing["amount_cents"] > 0, "amount_cents"].sum())
    labels.append(PAYBACK)
    amounts.append(payback)
    slots.append(PAYBACK_SLOT)
    parts = _parts(labels, amounts, slots)
    rows = parts[parts["amount_cents"] != 0]
    caption = (
        f"Your share is {fmt_money(your_share)}: what you paid minus what roommates paid back."
        if payback
        else None
    )
    return _finish("Rent & utilities", rows, "paid out", "No rent or utilities in this period.", caption)


def spending_by_account(tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    spend = _spending(tx, months)
    ids = tx.drop_duplicates("account")[["account", "account_id"]]
    order = sorted(set(tx["account_id"]))
    slots = {a: order.index(i) for a, i in zip(ids["account"], ids["account_id"])}
    by = spend.groupby("account")["cost"].sum()
    parts = _parts(by.index, by.values, [slots[a] for a in by.index])
    return _finish("Spending by account", fold_other(parts), "spent", "No spending in this period.")


_BREAKDOWNS = {
    "Spending by category": spending_by_category,
    "Spending by merchant": spending_by_merchant,
    "Income by source": income_by_source,
    "Rent & utilities": housing_by_part,
    "Spending by account": spending_by_account,
}
BREAKDOWNS: tuple[str, ...] = tuple(_BREAKDOWNS)


def breakdown(name: str, tx: pd.DataFrame, cats: Categories, months: list[str]) -> Breakdown:
    return _BREAKDOWNS[name](tx, cats, months)


ITEM_COLUMNS = ["date", "merchant", "category", "account", "amount_cents"]
ITEM_ORDERS = ("recent", "largest")


def breakdown_items(name: str, tx: pd.DataFrame, months: list[str], order: str = "recent") -> pd.DataFrame:
    """The transactions behind a breakdown (ITEM_COLUMNS), each one's amount the way the breakdown
    counts it: what went out for spending and rent & utilities (a refund or a roommate's payback is
    negative), what came in for income. "recent" puts the newest first, "largest" the biggest."""
    if name == "Income by source":
        rows = tx[(tx["kind"] == "income") & tx["month"].isin(months)].copy()
    elif name == "Rent & utilities":
        rows = tx[(tx["kind"] == "housing") & tx["month"].isin(months)].copy()
        rows["amount_cents"] = -rows["amount_cents"]
    else:
        rows = _spending(tx, months)
        rows["amount_cents"] = rows["cost"]
    keys = ["date", "amount_cents"] if order == "recent" else ["amount_cents", "date"]
    rows = rows.sort_values([*keys, "merchant"], ascending=[False, False, True], kind="stable")
    out = rows[ITEM_COLUMNS].reset_index(drop=True)
    out["amount_cents"] = out["amount_cents"].astype("int64")
    return out


_PART_COLUMN = {
    "Spending by category": "category",
    "Spending by merchant": "merchant",
    "Income by source": "merchant",
    "Spending by account": "account",
}


def part_items(b: Breakdown, label: str, tx: pd.DataFrame, cats: Categories, months: list[str]) -> pd.DataFrame:
    """The transactions behind one part of breakdown `b` (a row's label), biggest first, amounts as
    breakdown_items counts them, so they add up to the part. The Other row holds everything no named
    row does."""
    items = breakdown_items(b.name, tx, months, "largest")
    if b.name == "Rent & utilities":
        if label == PAYBACK:
            rows = tx[(tx["kind"] == "housing") & tx["month"].isin(months) & (tx["amount_cents"] > 0)]
            rows = rows.sort_values(["amount_cents", "date"], ascending=False, kind="stable")
            return rows[ITEM_COLUMNS].reset_index(drop=True)
        mine = [c for c in cats.names if c in cats.housing and f"Your {c.lower()}" == label]
        return items[items["category"].isin(mine)].reset_index(drop=True)
    column = _PART_COLUMN[b.name]
    named = b.rows.loc[b.rows["slot"] != OTHER_SLOT, "label"]
    is_other = bool(((b.rows["label"] == label) & (b.rows["slot"] == OTHER_SLOT)).any())
    picked = ~items[column].isin(named) if is_other else items[column] == label
    return items[picked].reset_index(drop=True)


TILE_KINDS = {"income": ("income",), "housing": ("housing",), "spending": ("spending",),
              "investing": ("investing",), "net": ("income", "housing", "spending")}


def tile_items(key: str, tx: pd.DataFrame, months: list[str]) -> pd.DataFrame:
    """The transactions behind one of the Overview's tiles (TILE_KINDS' key), ITEM_COLUMNS plus kind,
    biggest first, each amount as the tile counts it so they add up to the tile: money in for
    income, money out for rent & utilities, spending and invested (a refund is negative), and for
    net the account's own sign (income in, the rest out)."""
    kinds = TILE_KINDS[key]
    rows = tx[tx["kind"].isin(kinds) & tx["month"].isin(months)].copy()
    if key not in ("income", "net"):
        rows["amount_cents"] = -rows["amount_cents"]
    rows = rows.assign(size=rows["amount_cents"].abs()).sort_values(
        ["size", "date", "merchant"], ascending=[False, False, True], kind="stable")
    out = rows[[*ITEM_COLUMNS, "kind"]].reset_index(drop=True)
    out["amount_cents"] = out["amount_cents"].astype("int64")
    return out


# --- extra KPIs --------------------------------------------------------------------------------


def savings_rate(sums: pd.Series) -> float | None:
    """Net ÷ income for the period (period_sum output); None without income."""
    income = int(sums["income"])
    return int(sums["net"]) / income if income > 0 else None


def average_daily_spending(tx: pd.DataFrame, totals: pd.DataFrame, months: list[str]) -> tuple[int, int]:
    """(cents a day, days). Days run from the first month with data in the window to the window's
    end, or to your latest transaction if that's sooner (a month still in progress)."""
    active = active_months(totals, months)
    if not active:
        return 0, 0
    start = pd.Period(active[0], freq="M").start_time.normalize()
    end = pd.Period(months[-1], freq="M").end_time.normalize()
    latest = tx["date"].max() if len(tx) else pd.NaT
    if pd.notna(latest) and latest.normalize() < end:
        end = latest.normalize()
    days = max(1, (end - start).days + 1)
    spent = int(_spending(tx, months)["cost"].sum())
    return round(spent / days), days


@dataclass(frozen=True)
class Change:
    ratio: float  # 0.25 = spending a quarter higher than before
    previous_months: list[str]
    previous_cents: int  # total spending in the previous window


def previous_months(months: list[str]) -> list[str]:
    """The same number of months, just before these."""
    return month_range(pd.Period(months[0], freq="M") - 1, len(months))


def spending_change(totals: pd.DataFrame, months: list[str]) -> Change | None:
    """Spending vs the previous window of the same length, as monthly averages over the months with
    data (so a window that starts before your first import compares fairly). None when there's
    nothing earlier to compare with."""
    if not months or not len(totals):
        return None
    before = previous_months(months)
    now_active, before_active = active_months(totals, months), active_months(totals, before)
    if not now_active or not before_active:
        return None
    now = int(totals.reindex(months, fill_value=0)["spending"].sum())
    then = int(totals.reindex(before, fill_value=0)["spending"].sum())
    if then <= 0:
        return None
    ratio = (now / len(now_active)) / (then / len(before_active)) - 1
    return Change(ratio, before, then)


@dataclass(frozen=True)
class Kpis:
    savings_rate: float | None
    daily_spending_cents: int
    days: int
    biggest_category: str | None
    biggest_cents: int
    biggest_share: float
    change: Change | None


def window_kpis(tx: pd.DataFrame, cats: Categories, totals: pd.DataFrame, months: list[str]) -> Kpis:
    sums = totals.reindex(months, fill_value=0).sum()
    daily, days = average_daily_spending(tx, totals, months)
    spend = _spending(tx, months)
    by = spend.groupby("category")["cost"].sum()
    by = by[by > 0].sort_values(ascending=False, kind="stable")
    total = int(spend["cost"].sum())
    biggest = (str(by.index[0]), int(by.iloc[0])) if len(by) else (None, 0)
    return Kpis(
        savings_rate=savings_rate(sums),
        daily_spending_cents=daily,
        days=days,
        biggest_category=biggest[0],
        biggest_cents=biggest[1],
        biggest_share=biggest[1] / total if total > 0 else 0.0,
        change=spending_change(totals, months),
    )


# --- merchants ---------------------------------------------------------------------------------


def top_merchants(tx: pd.DataFrame, months: list[str], n: int = 10) -> pd.DataFrame:
    """The merchants you spent most at: merchant, main category, transactions, total and average per
    transaction (refunds count as transactions and lower the total)."""
    columns = ["merchant", "category", "transactions", "total_cents", "average_cents"]
    spend = _spending(tx, months)
    if spend.empty:
        return pd.DataFrame(columns=columns)
    main = _main_category(spend)
    by = spend.groupby("merchant").agg(transactions=("cost", "size"), total_cents=("cost", "sum")).reset_index()
    by = by[by["total_cents"] > 0].sort_values(["total_cents", "merchant"], ascending=[False, True], kind="stable")
    by = by.head(n)
    return pd.DataFrame(
        {
            "merchant": list(by["merchant"]),
            "category": [main[m] for m in by["merchant"]],
            "transactions": [int(t) for t in by["transactions"]],
            "total_cents": [int(t) for t in by["total_cents"]],
            "average_cents": [round(int(t) / int(c)) for t, c in zip(by["total_cents"], by["transactions"])],
        },
        columns=columns,
    )


DAYS_PER_MONTH = 365.25 / 12
WEEKLY, FORTNIGHTLY = 12 / 52, 12 / 26  # in months, as recurring_charges' every_months
DAY_OF_MONTH_SLACK = 6  # a monthly bill can post a few days late (weekends, holidays)


def _days_apart(a: int, b: int) -> float:
    """Days between two days of the month, around the month's end: the 30th and the 2nd are 3 apart."""
    d = abs(a - b)
    return min(d, DAYS_PER_MONTH - d)


def schedule(dates: list[pd.Timestamp]) -> float | None:
    """How many months apart these charges come: WEEKLY, FORTNIGHTLY, or a whole number of months.
    None when they don't keep to a schedule.

    Every gap between charges must be within 4 days (or 20%, if more) of the typical gap. Charges a
    month or more apart must also land on about the same day of the month: a bill does, a shop you
    happen to visit every few months doesn't.
    """
    days = sorted(pd.Timestamp(d).normalize() for d in dates)
    gaps = [(b - a).days for a, b in zip(days, days[1:])]
    if not gaps:
        return None
    typical = float(pd.Series(gaps).median())
    slack = max(4.0, 0.2 * typical)
    if any(abs(g - typical) > slack for g in gaps):
        return None
    if typical < 10:
        return WEEKLY
    if typical < 21:
        return FORTNIGHTLY
    month_days = [d.day for d in days]
    spread = max(_days_apart(a, b) for i, a in enumerate(month_days) for b in month_days[i + 1 :])
    if spread > DAY_OF_MONTH_SLACK:
        return None
    return float(max(1, round(typical / DAYS_PER_MONTH)))


def how_often(every_months: float) -> str:
    """recurring_charges' every_months, in words."""
    if every_months < (WEEKLY + FORTNIGHTLY) / 2:
        return "Weekly"
    if every_months < 0.75:
        return "Every 2 weeks"
    n = round(every_months)
    return {1: "Monthly", 12: "Yearly"}.get(n, f"Every {n} months")


def next_charge(last: pd.Timestamp, every_months: float) -> pd.Timestamp:
    """When a charge on this schedule comes next: 7 or 14 days on for weekly and fortnightly, else the
    same day of the month that many months on (the 31st falls back to the month's last day)."""
    last = pd.Timestamp(last).normalize()
    if every_months < (WEEKLY + FORTNIGHTLY) / 2:
        return last + pd.Timedelta(days=7)
    if every_months < 0.75:
        return last + pd.Timedelta(days=14)
    return last + pd.DateOffset(months=round(every_months))


PRICE_CHANGE = 0.02  # a latest charge this far off the typical one counts as a price change
DUE_SOON_DAYS = 7


@dataclass(frozen=True)
class RecurringSummary:
    count: int
    monthly_cents: int
    yearly_cents: int


def recurring_summary(recurring: pd.DataFrame) -> RecurringSummary:
    """How many recurring charges, and what they cost a year and a month (a year's worth, over 12)."""
    yearly = int(recurring["yearly_cents"].sum()) if len(recurring) else 0
    return RecurringSummary(len(recurring), round(yearly / 12), yearly)


def price_change_cents(typical_cents: int, last_cents: int) -> int:
    """The latest charge less the typical one, when they differ by more than PRICE_CHANGE; else 0."""
    diff = last_cents - typical_cents
    return diff if typical_cents and abs(diff) > PRICE_CHANGE * typical_cents else 0


def recurring_in_order(recurring: pd.DataFrame, today) -> pd.DataFrame:
    """Due soon first (the next charge no more than DUE_SOON_DAYS after `today`, soonest first), then
    the rest in recurring_charges' order (biggest yearly cost first). Adds a `due_soon` column."""
    out = recurring.copy()
    today = pd.Timestamp(today).normalize()
    out["due_soon"] = [(pd.Timestamp(n) - today).days <= DUE_SOON_DAYS for n in out["next_date"]]
    soon = out[out["due_soon"]].sort_values(["next_date", "merchant"], kind="stable")
    return pd.concat([soon, out[~out["due_soon"]]]).reset_index(drop=True)


def recurring_charges(
    tx: pd.DataFrame,
    history: list[str],
    window: list[str],
    min_months: int = 3,
    tolerance: float = 0.15,
) -> pd.DataFrame:
    """Charges that come back: the same merchant in at least `min_months` distinct months of `history`,
    on a regular schedule (see `schedule`), with every charge within ±15% of the typical (median) one.
    Only merchants charged during `window` are listed, biggest yearly cost first.

    Spending only: rent and utilities have their own tile. Refunds are ignored. Yearly cost is the
    typical charge times how many times a year the schedule comes round. `last_cents` is the latest
    charge and `next_date` when the next one is due (`next_charge`).
    """
    columns = ["merchant", "category", "months", "every_months", "typical_cents", "yearly_cents", "last_date",
               "last_cents", "next_date"]
    charges = _spending(tx, history)
    charges = charges[charges["cost"] > 0]  # refunds aren't charges
    main = _main_category(charges) if len(charges) else {}
    found = []
    for merchant, rows in charges.groupby("merchant"):
        months = rows["month"].nunique()
        if months < min_months or not rows["month"].isin(window).any():
            continue
        typical = float(rows["cost"].median())
        if (abs(rows["cost"] - typical) > tolerance * typical).any():
            continue
        every = schedule(list(rows["date"]))
        if every is None:
            continue
        last_date = rows["date"].max()
        last = rows.loc[rows["date"] == last_date, "cost"].iloc[-1]
        found.append(
            (merchant, main[merchant], months, every, round(typical), round(typical * 12 / every), last_date,
             int(last), next_charge(last_date, every))
        )
    if not found:
        return pd.DataFrame(columns=columns)
    out = pd.DataFrame(found, columns=columns)
    return out.sort_values(["yearly_cents", "merchant"], ascending=[False, True], kind="stable").reset_index(drop=True)
