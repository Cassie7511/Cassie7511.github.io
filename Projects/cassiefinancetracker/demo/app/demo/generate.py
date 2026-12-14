"""Made-up Wells Fargo records for trying the dashboard. `python demo/generate.py` rewrites them.

Three accounts, Dec 2025 to Nov 2026 (END), shaped like real "Comma Delimited" downloads:
  checking  $2,500 pay on about the 1st and the 15th, $1,750 rent, PG&E and Comcast, $600 a month
            to savings, now and then a Venmo, Zelle or ATM withdrawal, and on the 25th (or the
            business day before) the card paid in full for last month's charges
  savings   the $600 coming in, $250 a month to Edward Jones, a few cents of interest, and now
            and then a move back to checking
  credit    the Active Cash Visa: about $1,000 a month of subscriptions and everyday spending, a
            few returns, and checking's payments ("PAYMENT - THANK YOU"). The card is new in the
            first month, so nothing is owed before it and its first payment is the month after.
and demo_balances.csv, the values the app stores for net worth (and demo_holdings, what Edward Jones
holds on END, in code: real funds, made-up amounts and prices):
  each bank account's balance and the card's (what it owes, stored negative) on END: the opening
  balance below plus a year of transactions. Rolled back, neither bank account ever dips below
  zero and the card never owes less than nothing. And the Edward Jones investment account's value
  on every day from the month end before the year: at each month end, last month's value moved
  -3%..+4% by the market plus the $250 savings sent that month; in between, the market moves a
  little on each business day (see edward_jones_values) and each $250 shows on the day it lands.
The app names each account as it names a new Plaid account: "Everyday Checking ••2222" and so on
(ACCOUNTS, app_name). Everyone in it is invented: Pat Sample (the account holder), Jordan,
Northwind Labs (employer), Harbor View Apts (landlord). Merchants are common chains that
rules.yaml knows; a few Venmo, Zelle and ATM rows match no rule, so the Uncategorized filter and
Remember have something to do.

Deterministic: one seed, one output. tests/test_demo.py checks the committed CSVs still equal
generate(), so edit this file and re-run it rather than editing the CSVs.
"""

from __future__ import annotations

import calendar
import csv
import functools
import io
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from random import Random

DEMO_DIR = Path(__file__).resolve().parent
CHECKING, SAVINGS, CREDIT = "demo_checking.csv", "demo_savings.csv", "demo_credit.csv"
BALANCES = "demo_balances.csv"
END = date(2026, 11, 30)  # the last day of the records, and the day of the balances
HEADER = ("DATE", "DESCRIPTION", "AMOUNT", "CHECK #", "STATUS")
BALANCES_HEADER = ("ACCOUNT", "AS OF", "VALUE")

# The demo's accounts, as Plaid would list them: (name, mask, type, institution, its records file,
# or None for values only).
ACCOUNTS = (
    ("Everyday Checking", "2222", "checking", "Wells Fargo", CHECKING),
    ("Way2Save Savings", "1111", "savings", "Wells Fargo", SAVINGS),
    ("Active Cash Visa", "1234", "credit", "Wells Fargo", CREDIT),
    ("Edward Jones", "4410", "investment", "Edward Jones", None),
)


def app_name(plaid_name: str, mask: str) -> str:
    """The app's name for an account (what plaid_link.label calls a new one): "Everyday Checking ••2222"."""
    return f"{plaid_name} ••{mask}"


NAMES = {filename: app_name(name, mask) for name, mask, _, _, filename in ACCOUNTS if filename}
EDWARD_JONES = next(app_name(name, mask) for name, mask, kind, _, _ in ACCOUNTS if kind == "investment")
# What each account held before its first transaction. Checking stays above zero even on Dec 1,
# 2025 if the rent posts before the paycheck. The card is new: nothing owed.
OPENING = {CHECKING: 185000, SAVINGS: 420000, CREDIT: 0}
EDWARD_JONES_OPENING = 850000  # its value at the end of the month before the first statement
MARKET_MOVE = (-0.03, 0.04)  # a month's market move, before that month's contribution
DAILY_MOVE = 0.005  # a business day's random step, at most, as a share of the month's first value

HOLDER = "PAT SAMPLE"
CARD = "CARD 1234"  # the debit card, on checking's ATM lines
CARD_PAYMENT = "PAYMENT - THANK YOU"  # the credit card's side of a payment from checking
CARD_DUE = 25  # checking pays the card on this day (or the business day before)
CHECKING_TO = "SAMPLE P EVERYDAY CHECKING XXXXXX2222"
SAVINGS_TO = "SAMPLE P WAY2SAVE SAVINGS XXXXXX1111"
MONTH_ABBR = ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC")
DAY_ABBR = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")
# Reference codes skip vowels and Y, so a random one can't spell a merchant that rules.yaml knows.
REF_CHARS = "BCDFGHJKLMNPQRSTVWXZ0123456789"

PAY, RENT, COMCAST, TO_SAVINGS, INVESTING = 250000, -175000, -7032, -60000, -25000
SPENDING_TARGET = (97500, 102500)  # each month's everyday spending, in cents
BACK_TO_CHECKING = (15000, 17500, 20000, 22500, 27500, 30000)  # never 250.00, the Edward Jones amount

# Card merchants: (description, city, state). "{code}", "{ride}" and "{spot}" are filled per purchase.
Merchant = tuple[str, str, str]
SUBSCRIPTIONS: list[tuple[int, Merchant, int]] = [  # (day of month billed, merchant, cents)
    (4, ("SPOTIFY USA", "NEW YORK", "NY"), 1199),
    (7, ("DOORDASHDASHPASS", "SAN FRANCISCO", "CA"), 999),
    (12, ("NETFLIX.COM", "LOS GATOS", "CA"), 1549),
    (21, ("APPLE.COM/BILL", "CUPERTINO", "CA"), 299),
]
# Everyday spending: category → share of the month, and (merchant, relative size, min, max visits).
EVERYDAY: dict[str, tuple[int, list[tuple[Merchant, float, int, int]]]] = {
    "Groceries": (30, [
        (("SAFEWAY #1490", "OAKLAND", "CA"), 1.0, 2, 3),
        (("TRADER JOE S #072", "OAKLAND", "CA"), 1.0, 1, 3),
        (("COSTCO WHSE #0018", "RICHMOND", "CA"), 2.6, 1, 1),
        (("WHOLE FOODS MKT #10233", "BERKELEY", "CA"), 0.9, 0, 1),
        (("7-ELEVEN 23817", "OAKLAND", "CA"), 0.25, 0, 1),
    ]),
    "Dining": (23, [
        (("STARBUCKS STORE 08812", "OAKLAND", "CA"), 0.35, 1, 3),
        (("PEET'S COFFEE 00123", "BERKELEY", "CA"), 0.35, 0, 2),
        (("CHIPOTLE 2271", "EMERYVILLE", "CA"), 0.8, 0, 2),
        (("DOORDASH*{spot}", "SAN FRANCISCO", "CA"), 1.6, 1, 2),
        (("IN-N-OUT 233", "OAKLAND", "CA"), 0.7, 0, 1),
        (("PANDA EXPRESS #1652", "ALAMEDA", "CA"), 0.7, 0, 1),
        (("TAQUERIA EL SOL", "OAKLAND", "CA"), 0.8, 0, 2),
        (("TST* LITTLE FIG CAFE", "BERKELEY", "CA"), 1.5, 0, 1),
    ]),
    "Transportation": (13, [
        (("SHELL OIL 57444712", "OAKLAND", "CA"), 2.0, 1, 1),
        (("CHEVRON 0204583", "BERKELEY", "CA"), 2.0, 1, 1),
        (("LYFT *RIDE {ride}", "LYFT.COM", "CA"), 1.0, 0, 2),
        (("OAKLAND PARKING METER", "OAKLAND", "CA"), 0.35, 1, 2),
    ]),
    "Shopping": (17, [
        (("AMAZON MKTPL*{code}", "AMZN.COM/BILL", "WA"), 1.0, 1, 3),
        (("TARGET 00027524", "EMERYVILLE", "CA"), 1.3, 1, 2),
    ]),
    "Health": (4, [(("CVS/PHARMACY #09217", "OAKLAND", "CA"), 1.0, 1, 2)]),
    "Personal Care": (3, [
        (("SEPHORA #0412", "EMERYVILLE", "CA"), 1.0, 0, 1),
        (("ULTA #1182", "ALAMEDA", "CA"), 1.0, 0, 1),
    ]),
}
DOORDASH_SPOTS = ("THAI BASIL", "GOLDEN WOK", "PHO SAIGON", "BURGER BARN")
STEAM: Merchant = ("STEAMGAMES.COM", "BELLEVUE", "WA")
SKATING: Merchant = ("SHARKS ICE OAKLAND", "OAKLAND", "CA")
REFUNDABLE: list[Merchant] = [merchant for merchant, *_ in EVERYDAY["Shopping"][1]]


@dataclass(frozen=True)
class Txn:
    day: date
    amount_cents: int
    description: str
    category: str | None  # what rules.yaml should file it under; None = matches no rule on purpose


class _Rng:
    """Everything is drawn from Random.random(), the one method Python promises won't change
    between versions, so the committed CSVs stay equal to generate() after a Python upgrade."""

    def __init__(self, seed: int):
        self._r = Random(seed)

    def random(self) -> float:
        return self._r.random()

    def randint(self, lo: int, hi: int) -> int:
        return lo + int(self.random() * (hi - lo + 1))

    def uniform(self, lo: float, hi: float) -> float:
        return lo + (hi - lo) * self.random()

    def choice(self, seq):
        return seq[self.randint(0, len(seq) - 1)]

    def sample(self, seq, k: int) -> list:
        pool = list(seq)
        return [pool.pop(self.randint(0, len(pool) - 1)) for _ in range(min(k, len(pool)))]

    def code(self, n: int, chars: str = REF_CHARS) -> str:
        return "".join(self.choice(chars) for _ in range(n))

    def digits(self, n: int) -> str:
        return self.code(n, "0123456789")


# --- Bank calendar -----------------------------------------------------------------------------


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    days = [d for d in range(1, calendar.monthrange(year, month)[1] + 1) if date(year, month, d).weekday() == weekday]
    return date(year, month, days[n])


@functools.cache
def bank_holidays(year: int) -> frozenset[date]:
    """Federal Reserve holidays, when nothing posts. One on a Sunday is observed on Monday."""
    fixed = (date(year, 1, 1), date(year, 6, 19), date(year, 7, 4), date(year, 11, 11), date(year, 12, 25))
    return frozenset({d + timedelta(days=1) if d.weekday() == 6 else d for d in fixed} | {
        _nth_weekday(year, 1, 0, 2),   # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 2),   # Presidents Day
        _nth_weekday(year, 5, 0, -1),  # Memorial Day
        _nth_weekday(year, 9, 0, 0),   # Labor Day
        _nth_weekday(year, 10, 0, 1),  # Columbus Day
        _nth_weekday(year, 11, 3, 3),  # Thanksgiving
    })


def is_business_day(d: date) -> bool:
    return d.weekday() < 5 and d not in bank_holidays(d.year)


def next_business_day(d: date) -> date:
    while not is_business_day(d):
        d += timedelta(days=1)
    return d


def previous_business_day(d: date) -> date:
    while not is_business_day(d):
        d -= timedelta(days=1)
    return d


def business_days(year: int, month: int) -> list[date]:
    last = calendar.monthrange(year, month)[1]
    return [date(year, month, d) for d in range(1, last + 1) if is_business_day(date(year, month, d))]


def month_range(start: str, end: str) -> list[tuple[int, int]]:
    year, month = (int(p) for p in start.split("-"))
    stop = tuple(int(p) for p in end.split("-"))
    out = []
    while (year, month) <= stop:
        out.append((year, month))
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    if not out:
        raise ValueError(f"end {end} is before start {start}")
    return out


# --- Wells Fargo descriptions ------------------------------------------------------------------


def merchant_line(merchant: str, city: str, state: str) -> str:
    """A merchant as a card statement prints it: the name padded to 24 columns and the city to 14.
    It's the whole description on the credit card (rules.suggest_pattern reads the name from the
    first column)."""
    assert len(merchant) <= 22 and len(city) <= 13, (merchant, city)
    return f"{merchant:<24}{city:<14}{state}"


def debit_card(kind: str, authorized: date, merchant: str, city: str, state: str, rng: _Rng) -> str:
    """A debit card line: the kind padded to 40, when it was authorized, then the merchant line."""
    merchant = merchant_line(merchant, city, state)
    return f"{kind:<40}AUTHORIZED ON   {authorized:%m/%d} {merchant}  S{rng.digits(15)}   {CARD}"


def ach(company: str, entry: str, detail: str, name: str | None = HOLDER) -> str:
    """A bank-to-bank payment: company name padded to 17, entry description to 11, then the holder."""
    line = f"{company:<17}{entry:<11}{detail}"
    return f"{line}  {name}" if name else line


def transfer(direction: str, account: str, ref: str, day: date) -> str:
    return f"ONLINE TRANSFER {direction} {account} REF #{ref} ON {day:%m/%d/%y}"


def dollars(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}{abs(cents) // 100}.{abs(cents) % 100:02d}"


# --- One month ---------------------------------------------------------------------------------


@dataclass
class _Ids:
    """Numbers that stay the same on every statement: account numbers and company IDs."""

    payroll: str
    pge: str
    comcast: str
    edward_jones: str


class _Month:
    def __init__(self, rng: _Rng, ids: _Ids, year: int, month: int):
        self.rng, self.ids, self.year, self.month = rng, ids, year, month
        self.days = business_days(year, month)
        self.checking: list[Txn] = []
        self.savings: list[Txn] = []
        self.credit: list[Txn] = []

    def day(self, n: int) -> date:
        return date(self.year, self.month, n)

    def purchase(self, posted: date, merchant: Merchant, cents: int, category: str, returned: bool = False) -> str:
        """Add a purchase to the credit card, or with `returned` the money back for one. Returns the
        merchant as printed (with its order code, which a return repeats)."""
        name, city, state = merchant
        if "{code}" in name:
            name = name.format(code=self.rng.code(9))
        elif "{ride}" in name:  # a ride posts 0 to 3 days after it
            ridden = posted - timedelta(days=self.rng.choice((0, 1, 1, 2, 3)))
            hour = f"{self.rng.randint(1, 11)}{self.rng.choice(('AM', 'PM'))}"
            name = name.format(ride=f"{DAY_ABBR[ridden.weekday()]} {hour}")
        elif "{spot}" in name:
            name = name.format(spot=self.rng.choice(DOORDASH_SPOTS))
        self.credit.append(Txn(posted, cents if returned else -cents, merchant_line(name, city, state), category))
        return name

    def charges(self) -> int:
        """What this month's card purchases came to, net of returns (negative: money owed)."""
        return sum(t.amount_cents for t in self.credit if t.description != CARD_PAYMENT)

    def pay_card(self, owed: int) -> None:
        """AutoPay: checking pays the card what last month's charges came to, both sides the same day."""
        if not owed:
            return
        day = previous_business_day(self.day(CARD_DUE))
        autopay = ach("WF CREDIT CARD", "AUTO PAY", f"{day:%y%m%d} ACTIVE CASH VISA XXXX1234")
        self.checking.append(Txn(day, -owed, autopay, None))
        self.credit.append(Txn(day, owed, CARD_PAYMENT, None))

    def income_and_bills(self) -> None:
        first = self.days[0]  # the 1st, or the next business day: pay and rent both stay in the month
        for payday in (first, previous_business_day(self.day(15))):
            self.checking.append(Txn(payday, PAY, ach("NORTHWIND LABS", "PAYROLL", f"PPD ID: {self.ids.payroll}",
                                                      name=None), None))
        self.checking.append(Txn(first, RENT, ach("HARBOR VIEW APTS", "RENT", f"WEB PMTS {self.rng.code(6)}"), "Rent"))

        winter = self.month in (12, 1, 2)
        pge = self.rng.randint(7400, 9500) if winter else self.rng.randint(4500, 7200)
        bill = f"WEB ONLINE {MONTH_ABBR[self.month - 1]} {self.year % 100:02d}"
        self.checking.append(Txn(next_business_day(self.day(self.rng.randint(8, 12))), -pge,
                                 ach("PGANDE", bill, self.ids.pge), "Utilities"))
        self.checking.append(Txn(next_business_day(self.day(18)), COMCAST,
                                 ach("COMCAST-XFINITY", "CABLE SVCS", self.ids.comcast), "Utilities"))

    def savings_moves(self, back_to_checking: bool) -> None:
        moved = next_business_day(self.days[0] + timedelta(days=self.rng.randint(1, 4)))
        self.move(moved, TO_SAVINGS)
        if back_to_checking:
            self.move(self.rng.choice([d for d in self.days if 8 <= d.day <= 26]), self.rng.choice(BACK_TO_CHECKING))
        self.savings.append(Txn(next_business_day(self.day(20)), INVESTING,
                                ach("EDWARD JONES", "INVESTMENT", self.ids.edward_jones, name="Pat Sample"),
                                "Investing"))
        self.savings.append(Txn(self.days[-1], self.rng.randint(3, 12), "INTEREST PAYMENT", "Income"))

    def move(self, day: date, checking_cents: int) -> None:
        """Checking → savings when checking_cents < 0, savings → checking when > 0. Same ref both sides."""
        ref = "IB0" + self.rng.code(7)
        out_of_checking = checking_cents < 0
        self.checking.append(Txn(day, checking_cents,
                                 transfer("TO" if out_of_checking else "FROM", SAVINGS_TO, ref, day), None))
        self.savings.append(Txn(day, -checking_cents,
                                transfer("FROM" if out_of_checking else "TO", CHECKING_TO, ref, day), None))

    def spending(self, refund: bool, zelle: bool, atm: bool, venmo: bool) -> None:
        """The month's spending, a round target: purchases on the credit card; Venmo, Zelle and the
        ATM out of checking."""
        rng = self.rng
        target = rng.randint(*SPENDING_TARGET)
        spent = 0

        for billed, merchant, cents in SUBSCRIPTIONS:
            self.purchase(next_business_day(self.day(billed)), merchant, cents, "Subscriptions")
            spent += cents

        if rng.random() < 0.75:
            cents = rng.choice((999, 1499, 1999, 2999, 3999, 5999))
            self.purchase(rng.choice(self.days), STEAM, cents, "Entertainment")
            spent += cents
        if rng.random() < 0.4:
            cents = rng.choice((1800, 2400))
            self.purchase(rng.choice(self.days), SKATING, cents, "Entertainment")
            spent += cents

        # The deliberately uncategorized: nothing in rules.yaml names a Venmo friend, Zelle or an ATM.
        if venmo:
            cents = rng.choice((1500, 2000, 2500, 3000, 4000))
            self.checking.append(Txn(rng.choice(self.days), -cents, ach("VENMO", "PAYMENT", rng.digits(10)), None))
            spent += cents
        if zelle:
            cents, day = rng.choice((4500, 6000, 9000)), rng.choice(self.days)
            self.checking.append(Txn(day, -cents, f"ZELLE TO JORDAN ON {day:%m/%d} REF # PP0{rng.code(7)} TICKETS",
                                     None))
            spent += cents
        if atm:
            cents, day = rng.choice((4000, 6000, 10000)), rng.choice(self.days)
            line = debit_card("ATM WITHDRAWAL", day - timedelta(days=rng.choice((0, 0, 1))), "1200 LAKESHORE AVE",
                              "OAKLAND", "CA", rng)
            line = line.replace(f"   {CARD}", f"   ATM ID {rng.digits(4)}{rng.choice('BCDFGHJKL')}   {CARD}")
            self.checking.append(Txn(day, -cents, line, None))
            spent += cents

        # The rest of the target, shared out over the everyday categories and then their merchants.
        weights = {cat: share * rng.uniform(0.85, 1.15) for cat, (share, _) in EVERYDAY.items()}
        budgets = _split(target - spent, list(weights.values()))
        for (category, (_, merchants)), budget in zip(EVERYDAY.items(), budgets):
            visits = [rng.randint(lo, hi) for _, _, lo, hi in merchants]
            if not any(visits):
                visits[rng.randint(0, len(visits) - 1)] = 1
            trips = [(m, size) for (m, size, _, _), n in zip(merchants, visits) for _ in range(n)]
            amounts = _split(budget, [size * rng.uniform(0.7, 1.3) for _, size in trips])
            for (merchant, _), cents in zip(trips, amounts):
                self.purchase(rng.choice(self.days), merchant, cents, category)

        if refund:  # bought and sent back within the month, so the month's spending nets out
            merchant, cents = rng.choice(REFUNDABLE), rng.randint(1999, 8999)
            bought = rng.choice([d for d in self.days if d.day <= 12])
            printed = self.purchase(bought, merchant, cents, "Shopping")
            merchant = (printed, *merchant[1:])  # the return shows the same order code
            self.purchase(next_business_day(bought + timedelta(days=rng.randint(5, 10))), merchant, cents,
                          "Shopping", returned=True)


def _split(total: int, weights: list[float]) -> list[int]:
    """Cents shared out in proportion to weights; the largest share takes the rounding."""
    parts = [int(total * w / sum(weights)) for w in weights]
    parts[max(range(len(parts)), key=parts.__getitem__)] += total - sum(parts)
    return parts


# --- Whole statements --------------------------------------------------------------------------


def transactions(start: str = "2025-12", end: str = "2026-11", seed: int = 7) -> dict[str, list[Txn]]:
    """File name → its rows, newest first, as they appear in the CSV."""
    rng = _Rng(seed)
    ids = _Ids(payroll=rng.digits(10), pge=rng.digits(14), comcast=rng.digits(16), edward_jones=rng.digits(10))
    months = month_range(start, end)
    n = len(months)
    refunds = set(rng.sample(range(n), max(1, round(n / 4))))
    zelles = set(rng.sample(range(n), max(1, n // 6)))
    atms = set(rng.sample(range(n), max(1, n // 4)))
    back_to_checking = set(rng.sample(range(n), max(1, n // 4)))

    checking: list[Txn] = []
    savings: list[Txn] = []
    credit: list[Txn] = []
    owed = -OPENING[CREDIT]  # last month's card charges, which this month pays
    for i, (year, month) in enumerate(months):
        m = _Month(rng, ids, year, month)
        m.income_and_bills()
        m.savings_moves(back_to_checking=i in back_to_checking)
        m.pay_card(owed)
        m.spending(refund=i in refunds, zelle=i in zelles, atm=i in atms, venmo=rng.random() < 0.45)
        owed = -m.charges()
        checking += m.checking
        savings += m.savings
        credit += m.credit
    return {CHECKING: _newest_first(checking), SAVINGS: _newest_first(savings), CREDIT: _newest_first(credit)}


def _newest_first(rows: list[Txn]) -> list[Txn]:
    order = sorted(range(len(rows)), key=lambda i: (rows[i].day, i), reverse=True)
    return [rows[i] for i in order]


def to_csv(rows: list[Txn]) -> str:
    """Wells Fargo's download: every field quoted, a header row, CRLF line endings."""
    lines = [HEADER] + [(f"{t.day:%m/%d/%Y}", t.description, dollars(t.amount_cents), "", "Posted") for t in rows]
    for cells in lines:
        assert not any('"' in c for c in cells), cells
    return "".join(",".join(f'"{c}"' for c in cells) + "\r\n" for cells in lines)


# --- Balances ----------------------------------------------------------------------------------


def balance_rows(rows: dict[str, list[Txn]], start: str, end: str, seed: int) -> list[tuple[str, date, int]]:
    """(app account name, as of, cents), as the app stores them: each bank account's balance and
    the card's (owed, so negative) at the end of the last month (END), then Edward Jones's value on
    every day from the month end before the first."""
    months = month_range(start, end)
    last = month_end(*months[-1])
    out = [(NAMES[f], last, OPENING[f] + sum(t.amount_cents for t in rows[f])) for f in (CHECKING, SAVINGS, CREDIT)]
    out += [(EDWARD_JONES, day, cents) for day, cents in edward_jones_values(rows[SAVINGS], months, seed)]
    return out


def edward_jones_values(savings: list[Txn], months: list[tuple[int, int]], seed: int) -> list[tuple[date, int]]:
    """(day, cents) for every day from the month end before the first month to the last month end.

    Month ends: last month's value, moved -3%..+4% by the market, plus the $250 savings sent that
    month. The days between: the market moves only on business days, by the month's move spread
    evenly over them plus a random walk (each step at most DAILY_MOVE of the month's first value)
    tied down to zero at both ends, so every month end lands exactly. Weekends and holidays keep
    the day before's value, and money from savings counts from the day it lands."""
    sent: dict[date, int] = {}  # day → what savings sent to Edward Jones
    for t in savings:
        if t.category == "Investing":
            sent[t.day] = sent.get(t.day, 0) - t.amount_cents
    market = _Rng(seed + 52)  # its own stream, so the statements stay as they were; a year with dips
    wiggle = _Rng(seed + 53)  # the days between draw from another, so the month ends stay exactly as they were
    value = EDWARD_JONES_OPENING
    out = [(month_end(*months[0], back=1), value)]  # the statement before the demo year
    for year, month in months:
        days = [date(year, month, d) for d in range(1, calendar.monthrange(year, month)[1] + 1)]
        put_in = sum(sent.get(d, 0) for d in days)
        moved = round(value * (1 + market.uniform(*MARKET_MOVE))) - value  # the market's part of the month
        n = sum(map(is_business_day, days))
        walk = [0]
        for _ in range(n):
            walk.append(walk[-1] + round(value * wiggle.uniform(-DAILY_MOVE, DAILY_MOVE)))
        k = deposited = 0  # business days so far; money in so far
        for d in days:
            k += is_business_day(d)
            deposited += sent.get(d, 0)
            out.append((d, value + round((moved - walk[n]) * k / n) + walk[k] + deposited))
        value += moved + put_in
        assert out[-1] == (days[-1], value)
    return out


# What Edward Jones holds in the demo (plaid_demo serves it as Plaid's holdings): real, well-known
# funds (the user's choice, 2026-12-13), with made-up shares of the value and made-up prices, so the
# parts add up to the demo's value, not to anything the funds really cost. (security id, ticker, name,
# Plaid's type, share of the value, made-up price on END, cost basis as a share of the position's
# value on END)
DEMO_HOLDINGS = (
    ("demo-sec-vti", "VTI", "Vanguard Total Stock Market ETF", "etf", 0.38, 290.00, 0.82),
    ("demo-sec-agthx", "AGTHX", "American Funds Growth Fund of America", "mutual fund", 0.22, 74.00, 0.88),
    ("demo-sec-vxus", "VXUS", "Vanguard Total International Stock ETF", "etf", 0.15, 66.00, 0.93),
    ("demo-sec-bnd", "BND", "Vanguard Total Bond Market ETF", "etf", 0.14, 73.00, 1.02),
    ("demo-sec-aapl", "AAPL", "Apple Inc.", "equity", 0.07, 230.00, 0.75),
)
DEMO_CASH = ("demo-sec-cash", "CUR:USD", "U S Dollar", "cash")  # the rest, so the parts add up to the cent


@dataclass(frozen=True)
class Holding:
    security_id: str
    ticker: str
    name: str
    type: str
    quantity: float
    price: float
    value_cents: int
    cost_basis_cents: int | None


# How much each fund's price had moved by the day before END, beyond the account's own move (so the
# demo's day's gains differ by fund, as real ones do); fixed, so every build is the same.
DEMO_DAY_BEFORE_MOVE = {"VTI": -0.004, "AGTHX": 0.006, "VXUS": -0.009, "BND": 0.002, "AAPL": 0.011}


def demo_holdings(value_cents: int, end_value_cents: int | None = None, day_before: bool = False) -> list[Holding]:
    """Edward Jones's holdings on a day it's worth `value_cents` (END's value is `end_value_cents`,
    the same unless given). Each fund holds the same number of shares every day: its share of END's
    value at its END price, to 4 places. Its value that day is its share of `value_cents` (whole
    cents), so its price moves with the account; cash is what's left, so the values add up to
    `value_cents` exactly. The cost basis is fixed (from END's value); cash has none. `day_before`:
    each fund's value less its DEMO_DAY_BEFORE_MOVE (so today's prices differ from yesterday's by
    more than the account's move, and not all the same way)."""
    end_value_cents = value_cents if end_value_cents is None else end_value_cents
    out = []
    for security_id, ticker, name, kind, share, end_price, basis in DEMO_HOLDINGS:
        quantity = round(end_value_cents * share / 100 / end_price, 4)
        cents = round(value_cents * share * (1 - DEMO_DAY_BEFORE_MOVE[ticker] if day_before else 1))
        out.append(Holding(security_id, ticker, name, kind, quantity, round(cents / 100 / quantity, 4) if quantity
                           else end_price, cents, round(end_value_cents * share * basis)))
    rest = value_cents - sum(h.value_cents for h in out)
    security_id, ticker, name, kind = DEMO_CASH
    out.append(Holding(security_id, ticker, name, kind, rest / 100, 1.0, rest, None))
    return out


def month_end(year: int, month: int, back: int = 0) -> date:
    """The last day of the month `back` months before year-month."""
    year, month = (year, month - back) if month > back else (year - 1, month - back + 12)
    return date(year, month, calendar.monthrange(year, month)[1])


def balances_csv(rows: list[tuple[str, date, int]]) -> str:
    """Quoted like the statements, with CRLF line endings; dates are YYYY-MM-DD."""
    lines = [BALANCES_HEADER] + [(name, day.isoformat(), dollars(cents)) for name, day, cents in rows]
    return "".join(",".join(f'"{c}"' for c in cells) + "\r\n" for cells in lines)


def read_balances(text: str) -> list[tuple[str, date, int]]:
    """demo_balances.csv → (account, as of, cents) rows."""
    reader = csv.reader(io.StringIO(text))
    if tuple(next(reader)) != BALANCES_HEADER:
        raise ValueError("not a demo balances file")
    return [(name, date.fromisoformat(day), int(Decimal(value) * 100)) for name, day, value in reader]


# --- Files -------------------------------------------------------------------------------------


def generate(start: str = "2025-12", end: str = "2026-11", seed: int = 7) -> dict[str, str]:
    """File name → text, for demo_checking.csv, demo_savings.csv, demo_credit.csv and demo_balances.csv."""
    rows = transactions(start, end, seed)
    files = {name: to_csv(txns) for name, txns in rows.items()}
    files[BALANCES] = balances_csv(balance_rows(rows, start, end, seed))
    return files


def main() -> None:
    for name, text in generate().items():
        (DEMO_DIR / name).write_text(text, encoding="utf-8", newline="")
        print(f"wrote {DEMO_DIR / name} ({text.count(chr(10)) - 1} rows)")


if __name__ == "__main__":
    main()
