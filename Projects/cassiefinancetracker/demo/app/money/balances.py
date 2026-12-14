"""Account balances and net worth, in integer cents.

Balances start from snapshots (the `balances` table: one value per account per day): Plaid stores
one for each linked account every sync, and the user can type one in on an account's card.

- Bank and credit accounts (checking, savings, credit): one end-of-day balance, as the bank showed
  it, is enough. The balance on any other day D is that snapshot rolled through the account's
  transactions: plus what posted after the snapshot up to D, minus what posted after D up to the
  snapshot. The most recent snapshot is the one used.
- Credit cards: the user types what they owe as a positive number; it's stored negative (a debt),
  the same sign as a purchase, so rolling and adding up work unchanged.
- Pending transactions (plaid_sync.pending_cents): checking and savings add them, from the
  snapshot's day on, so a pending paycheck counts as the bank's app shows it. Plaid's balance for
  those is the posted one. A card's balance from the bank already has its pending charges, and an
  investment's value isn't rolled, so neither adds them.
- Investment accounts (Edward Jones): the value on D is the latest one entered on or before D.
  Nothing rolls forward, because markets move; the value keeps its own date.
- Net worth adds every account's balance or value as of the latest date the app knows of (the
  later of the latest transaction and the latest snapshot). Accounts without a snapshot can't be
  counted; they're listed separately so a page can say so.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date

import pandas as pd

from money import db

INVESTMENT = "investment"
# The order the Overview lists accounts in under the net worth.
ACCOUNT_ORDER = ("checking", "savings", "credit", "investment")
WITH_PENDING = ("checking", "savings")  # the types whose balance adds pending transactions

Account = Mapping  # an accounts row (sqlite3.Row) or anything with id, name and type


@dataclass(frozen=True)
class Snapshot:
    account_id: int
    as_of: date
    value_cents: int


@dataclass(frozen=True)
class Balance:
    account_id: int
    name: str
    type: str
    cents: int | None  # None: no snapshot to work from
    as_of: date | None  # bank: the day asked about; investment: the date of the value used
    based_on: Snapshot | None  # the snapshot it comes from
    pending_cents: int = 0  # pending transactions counted in `cents` (checking and savings only)


@dataclass(frozen=True)
class NetWorth:
    as_of: date | None
    total_cents: int | None  # None when no account has a balance yet
    parts: tuple[Balance, ...]  # the accounts counted, in the order given
    missing: tuple[str, ...]  # names of accounts without a balance


@dataclass(frozen=True)
class InvestmentValue:
    total_cents: int | None  # None when no investment account has a value by the day
    dates: tuple[date, ...]  # the dates of the values counted, earliest first
    counted: tuple[str, ...]
    missing: tuple[str, ...]  # investment accounts with nothing entered by the day
    has_accounts: bool


def load_snapshots(conn: sqlite3.Connection, include_hidden: bool = True) -> list[Snapshot]:
    """Every account's snapshots; include_hidden=False leaves out the accounts the user hid."""
    shown = None if include_hidden else {a["id"] for a in db.list_accounts(conn, include_hidden=False)}
    return [
        Snapshot(r["account_id"], date.fromisoformat(r["as_of"]), r["value_cents"])
        for r in db.list_balances(conn)
        if shown is None or r["account_id"] in shown
    ]


def stored_cents(account_type: str, entered: int) -> int:
    """What the user typed → what's stored. A credit card's amount owed becomes a negative balance."""
    return -entered if account_type == "credit" else entered


def entered_cents(account_type: str, stored: int) -> int:
    """The reverse of stored_cents: a credit card's stored balance → the amount owed."""
    return -stored if account_type == "credit" else stored


def _own(snapshots: Iterable[Snapshot], account_id: int) -> list[Snapshot]:
    return sorted((s for s in snapshots if s.account_id == account_id), key=lambda s: s.as_of)


def bank_balance_on(snapshot: Snapshot, tx: pd.DataFrame, day: date) -> int:
    """The snapshot's account balance at the end of `day`, rolled through that account's rows of `tx`
    (a frame with account_id, date and amount_cents, like db.load_transactions)."""
    if tx.empty:
        return snapshot.value_cents
    rows = tx[tx["account_id"] == snapshot.account_id]
    dates, amounts = rows["date"], rows["amount_cents"]
    snap, target = pd.Timestamp(snapshot.as_of), pd.Timestamp(day)
    later = int(amounts[(dates > snap) & (dates <= target)].sum())  # posted after the snapshot, by the day
    undone = int(amounts[(dates > target) & (dates <= snap)].sum())  # posted after the day, by the snapshot
    return snapshot.value_cents + later - undone


def balance_on(account: Account, snapshots: Iterable[Snapshot], tx: pd.DataFrame, day: date,
               pending: Mapping[int, int] | None = None) -> Balance:
    """`pending`: account id → its pending transactions' cents (plaid_sync.pending_cents), added to
    a checking or savings balance on or after its snapshot's day."""
    own = _own(snapshots, account["id"])
    waiting = 0
    if account["type"] == INVESTMENT:
        used = next((s for s in reversed(own) if s.as_of <= day), None)
        cents, as_of = (used.value_cents, used.as_of) if used else (None, None)
    else:
        used = own[-1] if own else None
        cents, as_of = (bank_balance_on(used, tx, day), day) if used else (None, None)
        if used is not None and account["type"] in WITH_PENDING and day >= used.as_of:
            waiting = (pending or {}).get(account["id"], 0)
            cents += waiting
    return Balance(account["id"], account["name"], account["type"], cents, as_of, used, waiting)


def _last_transaction(tx: pd.DataFrame, account_id: int | None = None) -> date | None:
    rows = tx if account_id is None or tx.empty else tx[tx["account_id"] == account_id]
    return None if rows.empty else rows["date"].max().date()


def latest_date(snapshots: Iterable[Snapshot], tx: pd.DataFrame) -> date | None:
    days = [s.as_of for s in snapshots]
    if (last := _last_transaction(tx)) is not None:
        days.append(last)
    return max(days, default=None)


def current_balance(account: Account, snapshots: Iterable[Snapshot], tx: pd.DataFrame,
                    pending: Mapping[int, int] | None = None) -> Balance:
    """An account's balance as of its own latest day: its last transaction or its newest snapshot."""
    own = _own(snapshots, account["id"])
    days = [s.as_of for s in own]
    if account["type"] != INVESTMENT and (last := _last_transaction(tx, account["id"])) is not None:
        days.append(last)
    day = max(days, default=date.today())
    return balance_on(account, own, tx, day, pending)


def net_worth(accounts: Iterable[Account], snapshots: Iterable[Snapshot], tx: pd.DataFrame,
              pending: Mapping[int, int] | None = None) -> NetWorth:
    accounts, snapshots = list(accounts), list(snapshots)
    day = latest_date(snapshots, tx)
    if day is None:
        return NetWorth(None, None, (), tuple(a["name"] for a in accounts))
    found = [balance_on(a, snapshots, tx, day, pending) for a in accounts]
    parts = tuple(b for b in found if b.cents is not None)
    missing = tuple(b.name for b in found if b.cents is None)
    total = sum(b.cents for b in parts) if parts else None
    return NetWorth(day, total, parts, missing)


def in_account_order(parts: Iterable[Balance]) -> list[Balance]:
    """`parts` by type, in ACCOUNT_ORDER. Accounts of one type keep the order given (net_worth gives
    them in the order they were added); a type not in ACCOUNT_ORDER goes last."""
    rank = {kind: i for i, kind in enumerate(ACCOUNT_ORDER)}
    return sorted(parts, key=lambda b: rank.get(b.type, len(ACCOUNT_ORDER)))  # sorted() is stable


def investment_value(accounts: Iterable[Account], snapshots: Iterable[Snapshot], day: date) -> InvestmentValue:
    """What the investment accounts were worth at the end of `day` (e.g. the last day of a period)."""
    investments = [a for a in accounts if a["type"] == INVESTMENT]
    snapshots = list(snapshots)
    found = [balance_on(a, snapshots, pd.DataFrame(), day) for a in investments]
    counted = [b for b in found if b.cents is not None]
    return InvestmentValue(
        total_cents=sum(b.cents for b in counted) if counted else None,
        dates=tuple(sorted({b.as_of for b in counted})),
        counted=tuple(b.name for b in counted),
        missing=tuple(b.name for b in found if b.cents is None),
        has_accounts=bool(investments),
    )


# --- The Overview's Portfolio section ------------------------------------------------------------

PORTFOLIO_RANGES = ("1M", "3M", "6M", "YTD", "1Y", "All")
_RANGE_MONTHS = {"1M": 1, "3M": 3, "6M": 6, "1Y": 12}
# A bank row and a Plaid deposit of the same cents are one deposit when this many days apart or fewer.
DEPOSIT_MATCH_DAYS = 7


@dataclass(frozen=True)
class Portfolio:
    """The investment accounts over a range: their value, and the deposits. The dashed deposits line
    starts at the value on the range's first day and adds the money that went in since (less any
    that came back), so the value minus that line is what the market did."""

    # One row per value date: date, value_cents, put_in_cents (the dashed line: the first value plus
    # deposits since), deposits_cents (since the range started) and market_cents, so that
    # value = the first value + deposits + market.
    values: pd.DataFrame
    put_in: pd.DataFrame  # date, put_in_cents: a step line (the start, each deposit or withdrawal, the end)
    accounts: tuple[str, ...]  # the investment accounts with a value by the end, in the order given

    @property
    def start(self) -> date:
        return self.values["date"].iloc[0]

    @property
    def end(self) -> date:
        return self.values["date"].iloc[-1]

    @property
    def start_cents(self) -> int:
        return int(self.values["value_cents"].iloc[0])

    @property
    def value_cents(self) -> int:
        return int(self.values["value_cents"].iloc[-1])

    @property
    def change_cents(self) -> int:
        return self.value_cents - self.start_cents

    @property
    def change_ratio(self) -> float | None:
        return self.change_cents / self.start_cents if self.start_cents else None

    @property
    def added_cents(self) -> int:
        """Deposits during the range, net of any money that came back."""
        return int(self.values["put_in_cents"].iloc[-1]) - self.start_cents

    @property
    def market_cents(self) -> int:
        return self.change_cents - self.added_cents


def range_start(end: date, key: str, first: date) -> date:
    """Where a range ending at `end` starts. Month end to month end when `end` is a month end (the
    statements' dates), so 3M from Nov 30 starts on Aug 31. YTD starts at the end of last year."""
    if key == "All":
        return first
    if key == "YTD":
        return date(end.year - 1, 12, 31)
    months = _RANGE_MONTHS[key]
    month = pd.Period(end, freq="M")
    if end == month.end_time.date():
        return (month - months).end_time.date()
    return (pd.Timestamp(end) - pd.DateOffset(months=months)).date()


def _put_in_rows(df: pd.DataFrame, kinds: list[str], came_back) -> list[tuple[date, int, str]]:
    """money_put_in's rows, each with the bank's description."""
    return [
        (ts.date(), -int(cents), description)
        for ts, cents, kind, description in zip(df["date"], df["amount_cents"], kinds, df["raw_description"])
        if kind == "investing" or (cents > 0 and came_back(description, int(cents)))
    ]


def money_put_in(df: pd.DataFrame, kinds: list[str], came_back) -> pd.DataFrame:
    """Money into investments as (date, cents) rows: + what went in (the rows the totals count as
    investing, which is the Invested tile's money), − what came back: money in whose description
    `came_back(description, cents)` recognizes, such as EDWARD JONES, which rules.yaml files as a
    Transfer and the totals leave out."""
    rows = _put_in_rows(df, kinds, came_back)
    return pd.DataFrame({"date": [d for d, _, _ in rows], "cents": pd.Series([c for _, c, _ in rows], dtype="int64")})


def names_institution(description: str, institution: str) -> bool:
    """Whether a bank row's description names an account's institution: its name up to any " - "
    (Plaid's "Edward Jones - U.S. Clients Access" is EDWARD JONES on a statement), any case."""
    name = institution.casefold().split(" - ", 1)[0].strip()
    return bool(name) and name in description.casefold()


def deposits(
    df: pd.DataFrame,
    kinds: list[str],
    came_back,
    accounts: Iterable[Account],
    plaid_deposits: pd.DataFrame,
    from_plaid: set[int],
) -> pd.DataFrame:
    """Money into each investment account, for the Portfolio: date, cents (int64) and account_id
    (Int64; <NA> when the money is no one account's, so only All counts it).

    The bank's side is money_put_in's rows, each matched to the investment accounts in `accounts`
    whose institution it names. A row naming an account in `from_plaid` (an account whose login has
    delivered its deposits) is left out, since Plaid's record has it. A row naming one account is
    that account's; one naming none, or two or more, gets <NA>. After them come the `plaid_deposits`
    (plaid_sync.load_deposits' frame) of the accounts given that are in `from_plaid`.

    A bank row may name no account and still be one of those Plaid deposits, when the statement
    calls the institution something else (SCHWAB BROKERAGE for Charles Schwab). So a <NA> row is
    also left out when one of them has the same cents (into the account positive, so money that
    came back meets a withdrawal) within DEPOSIT_MATCH_DAYS days. Each Plaid deposit stands for one
    bank row at most: first the rows left out for naming a Plaid-fed account each use up one of that
    account's deposits (if one is that near), then the <NA> rows match only the deposits still
    unused. Both passes go oldest row first, through _use_plaid."""
    accounts = list(accounts)
    investments = [a for a in accounts if a["type"] == INVESTMENT]
    bank: list[tuple[date, int, object]] = []
    plaids_own: list[tuple[date, int, set[int]]] = []  # rows left out: Plaid has them
    for day, cents, description in _put_in_rows(df, kinds, came_back):
        named = [a["id"] for a in investments if names_institution(description, a["institution"])]
        if any(i in from_plaid for i in named):
            plaids_own.append((day, cents, set(named)))
            continue
        bank.append((day, cents, named[0] if len(named) == 1 else pd.NA))
    given = {a["id"] for a in accounts}
    plaid = [
        (day, int(cents), int(account_id))
        for day, cents, account_id in zip(plaid_deposits["date"], plaid_deposits["cents"], plaid_deposits["account_id"])
        if account_id in from_plaid and account_id in given
    ]
    unused = list(range(len(plaid)))
    for day, cents, named in sorted(plaids_own, key=lambda row: row[0]):
        _use_plaid(day, cents, plaid, unused, named)
    unnamed = sorted((i for i, (_, _, account_id) in enumerate(bank) if account_id is pd.NA), key=lambda i: bank[i][0])
    taken: set[int] = set()
    for i in unnamed:
        if _use_plaid(bank[i][0], bank[i][1], plaid, unused):
            taken.add(i)
    rows = [row for i, row in enumerate(bank) if i not in taken] + plaid
    return pd.DataFrame({
        "date": [d for d, _, _ in rows],
        "cents": pd.Series([c for _, c, _ in rows], dtype="int64"),
        "account_id": pd.Series([a for _, _, a in rows], dtype="Int64"),
    })


def _use_plaid(
    day: date, cents: int, plaid: list[tuple[date, int, int]], unused: list[int], of: set[int] | None = None
) -> bool:
    """Use up, for a bank row of `cents` on `day`, the unused Plaid deposit (`plaid` indexes in
    `unused`) with the same cents nearest in date, at most DEPOSIT_MATCH_DAYS away, the earlier on a
    tie; only the deposits of the accounts in `of`, when given. False, using up nothing, if none is."""
    near = [
        j for j in unused
        if plaid[j][1] == cents and abs((plaid[j][0] - day).days) <= DEPOSIT_MATCH_DAYS
        and (of is None or plaid[j][2] in of)
    ]
    if not near:
        return False
    unused.remove(min(near, key=lambda j: (abs((plaid[j][0] - day).days), plaid[j][0])))
    return True


def _portfolio_totals(
    accounts: list[Account], snapshots: Iterable[Snapshot]
) -> tuple[list[tuple[date, int]], list[Snapshot], tuple[str, ...]]:
    """(date, total) at each date an investment account has a value, each account's latest value
    carried forward; each account's first value; and the names of the accounts with a value."""
    names = {a["id"]: a["name"] for a in accounts if a["type"] == INVESTMENT}
    latest: dict[int, int] = {}
    firsts: list[Snapshot] = []
    points: dict[date, int] = {}
    for s in sorted((s for s in snapshots if s.account_id in names), key=lambda s: s.as_of):
        if s.account_id not in latest:
            firsts.append(s)
        latest[s.account_id] = s.value_cents
        points[s.as_of] = sum(latest.values())
    return sorted(points.items()), firsts, tuple(names[a["id"]] for a in accounts if a["id"] in latest)


def portfolio(accounts: Iterable[Account], snapshots: Iterable[Snapshot], flows: pd.DataFrame, key: str,
              between: tuple[date, date] | None = None) -> Portfolio | None:
    """The Portfolio over one of PORTFOLIO_RANGES, ending at the latest value. A range starts with
    the value carried to its first day, or at the first value if it reaches back further than
    that. `flows` is deposits' date and cents (or money_put_in's), for the accounts given. An
    account whose first value comes after the range starts brings that value with it, so it counts
    as a deposit, not as the market. None when nothing has a value yet.

    A flow with an account_id (deposits' frame) counts only after that account's own first value,
    which already holds everything put in before it: Plaid backfills a newly linked account's
    deposits from long before then. One for an account with no value yet counts nowhere. A flow
    with no account (<NA>, or a frame with no account_id column, like money_put_in's) is kept as
    before.

    `between` (start, end) instead of `key`: the Portfolio over those days (the Overview's period),
    ending at the last value on or before `end`; None when there's none by then."""
    totals, firsts, names = _portfolio_totals(list(accounts), snapshots)
    if between is not None:
        totals = [t for t in totals if t[0] <= between[1]]
        firsts = [s for s in firsts if s.as_of <= between[1]]
    if not totals:
        return None
    end = totals[-1][0]
    start = between[0] if between is not None else range_start(end, key, totals[0][0])
    before = [t for t in totals if t[0] <= start]
    if before:
        points = [(start, before[-1][1])] + [t for t in totals if t[0] > start]
    else:
        start, points = totals[0][0], totals

    moves: dict[date, int] = {}
    arrivals = [(s.as_of, s.value_cents) for s in firsts]
    first_value = {s.account_id: s.as_of for s in firsts}
    owners = flows["account_id"] if "account_id" in flows else [pd.NA] * len(flows)
    kept = [
        (day, cents)
        for day, cents, owner in zip(flows["date"], flows["cents"], owners)
        if pd.isna(owner) or (int(owner) in first_value and day > first_value[int(owner)])
    ]
    for day, cents in [*kept, *arrivals]:
        if start < day <= end:
            moves[day] = moves.get(day, 0) + int(cents)
    base = points[0][1]

    def put_in_by(day: date) -> int:
        return base + sum(c for d, c in moves.items() if d <= day)

    steps = [(start, base)] + [(d, put_in_by(d)) for d in sorted(moves)]
    if steps[-1][0] < end:
        steps.append((end, put_in_by(end)))
    put_in = [put_in_by(d) for d, _ in points]
    values = pd.DataFrame({
        "date": [d for d, _ in points],
        "value_cents": pd.Series([v for _, v in points], dtype="int64"),
        "put_in_cents": pd.Series(put_in, dtype="int64"),
        "deposits_cents": pd.Series([i - base for i in put_in], dtype="int64"),
        "market_cents": pd.Series([v - i for (_, v), i in zip(points, put_in)], dtype="int64"),
    })
    steps_frame = pd.DataFrame({
        "date": [d for d, _ in steps], "put_in_cents": pd.Series([c for _, c in steps], dtype="int64")
    })
    return Portfolio(values, steps_frame, names)
