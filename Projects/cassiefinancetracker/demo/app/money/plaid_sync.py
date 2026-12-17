"""Plaid connections in the database, and syncing their transactions, balances and investment values.

- An Item is one bank login at Plaid (`plaid_items`): its access token, which product it was
  connected for (transactions, or investments for Edward Jones), and its /transactions/sync cursor.
  Access tokens live only in the database, which never leaves the PC; an `Item`'s repr leaves the
  token out, so one that reaches a log or a page doesn't show it.
- A Link (`plaid_accounts`) sends one Plaid account's transactions into one app account, each app
  account at most once. Its cutover date is the day of the account's last CSV row: Plaid rows
  before it are ignored (NULL: take all of Plaid's history). Linking resets the Item's cursor, so
  the next sync reads its whole history again for the newly linked account.
- A sync (`sync_transactions`) reads every page of /transactions/sync since the Item's cursor (and
  /accounts/get when those pages leave out a linked account's balance), and only then writes, in
  one go: posted rows of linked accounts become transactions with the id `plaid:<transaction_id>`
  and our sign (Plaid's positive amount is money out), changed rows are updated (a category the
  user set stays), removed rows are deleted and their transfer partners released, transfers are
  flagged as after an import, each linked account gets today's balance, and the cursor moves on
  last. Pending rows of linked accounts wait apart, in `plaid_pending`, until they post: Plaid then
  removes the pending row and adds a posted one naming it (`pending_transaction_id`), which takes
  its place. Checking and savings balances count them (`pending_cents`). A failed read writes
  nothing, and the next sync starts again from the same cursor.
- On the cutover day a CSV row and a Plaid row can be one transaction. A Plaid row that finds an
  unmatched CSV row of its account with the same date and amount isn't stored: the CSV row keeps
  the Plaid row's id in `plaid_match` instead. So each CSV row covers one Plaid row however often
  the history is read again, and in whatever order.
- CSV rows are only ever ones imported before the app went Plaid-only (2026-12-03): nothing adds
  a CSV row to an account after it's linked, so the cutover is settled when the link is made.
- An investments Item (Edward Jones) brings no transactions: its sync (`sync_investments`) stores
  each linked account's value today from /investments/holdings/get, and what it holds (the same
  response's holdings joined to its securities) as today's snapshot in `holdings`. A bank login's
  investment account (an IRA) gets its value from the bank sync and no holdings: asking a bank
  login for them would start Plaid's Investments holdings subscription on it.
- Deposits (`sync_deposits`): after an Item's own sync, one that links an investment account reads
  /investments/transactions/get, two years back the first time (`deposits_through` NULL), else from
  30 days before the day the last fetch reached, and stores the cash moved into or out of those
  accounts in `investment_deposits` (into the account positive). A bank login's investments came
  after Link, so it asks with async_update, and Plaid answers PRODUCT_NOT_READY until it has them.
  An error there is the result's `deposits_error`, never the Item's `last_error`; `describe`
  notes it (all but PRODUCT_NOT_READY), and the next sync asks again.
- The tracking start (`tracking_from`, the meta key TRACKING_FROM that tools.start_tracking sets):
  nothing dated before it is stored, posted, pending or a deposit, and deposits are fetched from it.
  A stored row Plaid later dates before it stays on the start day (tools.bring_back puts deposits
  Plaid dated a day or two early there).
- `sync_all` syncs every Item by its product. When one fails, Plaid's error code (or another
  error's class name) goes in `last_error` and the others still sync, unless Plaid couldn't be
  reached at all (NETWORK): then the rest aren't tried. `describe` turns the results into the
  lines the pages show (this module never imports streamlit or the theme), and `sync_messages`
  does both in one call, any error outside an Item's sync included, for Sync now and the launch
  sync.
- `remove_items` closes every stored Item at Plaid (/item/remove), for the Accounts page's
  Disconnect and delete; it leaves the database to its caller.
- `delete_account` deletes one app account (a card's ⚙, Delete account). The last account linked
  on a login takes the login with it: removed at Plaid first, then forgotten here.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from decimal import Decimal

import pandas as pd

from money import balances, db, transfers
from money.plaid_client import Plaid, PlaidError

PLAID_BATCH_PREFIX = "plaid-"  # a sync's import_batch: plaid-<YYYYmmddTHHMMSS>-<institution>
PLAID_ID_PREFIX = "plaid:"  # a Plaid row's id: plaid:<transaction_id>
_NOT_PLAID = f"id NOT LIKE '{PLAID_ID_PREFIX}%'"  # SQL: a row that came from a CSV, not from Plaid
MUTATION = "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION"
MAX_RESTARTS = 3  # reads started again after a mutation before giving up
TRACKING_FROM = "tracking_from"  # meta: ISO day nothing before which is kept (tools.start_tracking)


def tracking_from(conn: sqlite3.Connection) -> date | None:
    """The first day the app keeps anything from, or None: everything Plaid has."""
    value = db.get_meta(conn, TRACKING_FROM)
    return date.fromisoformat(value) if value else None


@dataclass(frozen=True)
class Item:
    item_id: str
    institution: str
    access_token: str = field(repr=False)
    product: str
    cursor: str | None
    last_synced: str | None
    last_error: str | None


@dataclass(frozen=True)
class Link:
    plaid_account_id: str
    item_id: str
    account_id: int
    cutover: date | None


def add_item(conn: sqlite3.Connection, item_id: str, institution: str, access_token: str, product: str) -> None:
    """Store a newly connected Item, not yet synced."""
    with conn:
        conn.execute(
            "INSERT INTO plaid_items (item_id, institution, access_token, product) VALUES (?, ?, ?, ?)",
            (item_id, institution, access_token, product),
        )


def list_items(conn: sqlite3.Connection) -> list[Item]:
    """In the order they were added."""
    rows = conn.execute(
        "SELECT item_id, institution, access_token, product, cursor, last_synced, last_error"
        " FROM plaid_items ORDER BY rowid"
    ).fetchall()
    return [Item(*r) for r in rows]


def link_account(
    conn: sqlite3.Connection, plaid_account_id: str, item_id: str, account_id: int, cutover: date | None
) -> None:
    """Send a Plaid account into an app account. An app account links once: a second link raises
    sqlite3.IntegrityError and changes nothing."""
    with conn:
        conn.execute(
            "INSERT INTO plaid_accounts (plaid_account_id, item_id, account_id, cutover) VALUES (?, ?, ?, ?)",
            (plaid_account_id, item_id, account_id, cutover.isoformat() if cutover is not None else None),
        )
        conn.execute("UPDATE plaid_items SET cursor = NULL WHERE item_id = ?", (item_id,))


def _link(row) -> Link:
    plaid_account_id, item_id, account_id, cutover = row
    return Link(plaid_account_id, item_id, account_id, date.fromisoformat(cutover) if cutover else None)


_LINKS = "SELECT plaid_account_id, item_id, account_id, cutover FROM plaid_accounts"


def list_links(conn: sqlite3.Connection, item_id: str | None = None) -> list[Link]:
    """Every link, or one Item's, in the order they were made."""
    where, params = (" WHERE item_id = ?", (item_id,)) if item_id is not None else ("", ())
    return [_link(r) for r in conn.execute(f"{_LINKS}{where} ORDER BY rowid", params)]


def default_cutover(conn: sqlite3.Connection, account_id: int) -> date | None:
    """The day of the account's last CSV row (Plaid's own rows don't count), or None without any."""
    (last,) = conn.execute(
        f"SELECT MAX(date) FROM transactions WHERE account_id = ? AND {_NOT_PLAID}", (account_id,)
    ).fetchone()
    return date.fromisoformat(last) if last else None


# --- Syncing transactions ----------------------------------------------------------------------


def cents(amount: float | int | str) -> int:
    """Dollars → whole cents, through the amount's decimal text, so 19.99 is exactly 1999 (a float
    times 100 can land a hair under)."""
    return round(Decimal(str(amount)) * 100)


@dataclass(frozen=True)
class SyncResult:
    """What one sync did: rows inserted, updated and deleted, and balance snapshots written.
    `error` is Plaid's error code when the Item couldn't be synced (or, for an error that isn't
    Plaid's, the error's class name). `history_pending`: Plaid hasn't finished fetching the Item's
    history yet, so more of it comes on a later sync. `deposits`: deposit rows written this time
    (sync_deposits), those fetched again included; `deposits_error`: Plaid's error code (or another
    error's class name) when they couldn't be synced, though the Item itself synced. `holdings`:
    holdings rows written (an investments Item's snapshot of what its accounts hold)."""

    institution: str
    added: int
    modified: int
    removed: int
    balances: int
    error: str | None = None
    history_pending: bool = False
    deposits: int = 0
    deposits_error: str | None = None
    holdings: int = 0


HISTORY_DONE = "HISTORICAL_UPDATE_COMPLETE"  # /transactions/sync's transactions_update_status, all history in


@dataclass
class _Changes:
    """One complete read of /transactions/sync: every page since the cursor."""

    next_cursor: str | None
    added: list[dict] = field(default_factory=list)
    modified: list[dict] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)  # Plaid transaction ids
    accounts: list[dict] = field(default_factory=list)  # the last page's: the freshest balances
    update_status: str | None = None  # the last page's transactions_update_status, if it gave one

    @property
    def history_pending(self) -> bool:
        """Plaid is still fetching history (NOT_READY, INITIAL_UPDATE_COMPLETE, or it can't say);
        no status at all counts as done."""
        return self.update_status is not None and self.update_status != HISTORY_DONE


def _read_once(plaid: Plaid, item: Item) -> _Changes:
    changes = _Changes(next_cursor=item.cursor)
    while True:
        page = plaid.transactions_sync(item.access_token, changes.next_cursor)
        changes.added += page["added"]
        changes.modified += page["modified"]
        changes.removed += [r["transaction_id"] for r in page["removed"]]
        changes.accounts = page["accounts"]
        changes.update_status = page.get("transactions_update_status")
        changes.next_cursor = page["next_cursor"]
        if not page["has_more"]:
            return changes


def _read_changes(plaid: Plaid, item: Item) -> _Changes:
    """Every page since the Item's cursor. When Plaid's data changes mid-read
    (TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION), the read starts again from that cursor with
    nothing kept, as Plaid requires; the fourth such error, like any other, goes to the caller."""
    restarts = 0
    while True:
        try:
            return _read_once(plaid, item)
        except PlaidError as error:
            if error.code != MUTATION or restarts == MAX_RESTARTS:
                raise
            restarts += 1


def _row(txn: dict) -> tuple[str, date, int, str, str | None, str | None]:
    """A Plaid transaction as our row: id, date, amount in our sign, description, Plaid's category
    (detailed, else primary; None when Plaid sent none) and its confidence_level."""
    pfc = txn.get("personal_finance_category") or {}
    return (
        PLAID_ID_PREFIX + txn["transaction_id"],
        date.fromisoformat(str(txn["date"])),
        -cents(txn["amount"]),
        txn.get("original_description") or txn["name"],  # the bank's own text, which rules are written for
        pfc.get("detailed") or pfc.get("primary"),
        pfc.get("confidence_level"),
    )


def _insert(conn: sqlite3.Connection, txn: dict, link: Link, batch_id: str, start: date | None = None) -> bool:
    """Store a posted Plaid row, unless it's from before the tracking start (`start`) or the
    account's CSV rows already cover it. True if stored."""
    row_id, day, amount, description, category, confidence = _row(txn)
    if (link.cutover is not None and day < link.cutover) or (start is not None and day < start):
        return False
    if conn.execute("SELECT 1 FROM transactions WHERE id = ?", (row_id,)).fetchone():
        return False  # stored by an earlier sync; it never takes a CSV row as well
    if conn.execute(
        "SELECT 1 FROM transactions WHERE account_id = ? AND plaid_match = ?", (link.account_id, row_id)
    ).fetchone():
        return False  # a CSV row stands in for it already (any date: Plaid can move it off the cutover day)
    if day == link.cutover and conn.execute(
        "UPDATE transactions SET plaid_match = ? WHERE id = ("
        f" SELECT id FROM transactions WHERE account_id = ? AND date = ? AND amount_cents = ? AND {_NOT_PLAID}"
        " AND plaid_match IS NULL ORDER BY rowid LIMIT 1)",
        (row_id, link.account_id, day.isoformat(), amount),
    ).rowcount:
        return False  # the cutover day's CSV row has it
    return bool(conn.execute(
        "INSERT OR IGNORE INTO transactions"
        " (id, account_id, date, amount_cents, raw_description, plaid_category, plaid_confidence, import_batch)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (row_id, link.account_id, day.isoformat(), amount, description, category, confidence, batch_id),
    ).rowcount)


def _update(conn: sqlite3.Connection, txn: dict, start: date | None = None) -> bool:
    """A stored row Plaid changed: the rules look at it again, but a category already set stays
    (the rules never overwrite the user's). A date before the tracking start (`start`) becomes the
    start: a deposit tools.bring_back put there stays there. False if it isn't stored."""
    row_id, day, amount, description, category, confidence = _row(txn)
    if start is not None and day < start:
        day = start
    return bool(conn.execute(
        "UPDATE transactions SET date = ?, amount_cents = ?, raw_description = ?, plaid_category = ?,"
        " plaid_confidence = ?, rules_checked = 0 WHERE id = ?",
        (day.isoformat(), amount, description, category, confidence, row_id),
    ).rowcount)


def _remove(conn: sqlite3.Connection, transaction_ids: Iterable[str]) -> int:
    """Delete the rows Plaid removed: their transfer partners are released and paired again where
    they can be. A CSV row that stood in for one is freed. Returns how many rows were deleted."""
    ids = [(PLAID_ID_PREFIX + t,) for t in transaction_ids]
    if not ids:
        return 0
    released = transfers.release_partners(conn, [i for (i,) in ids])
    deleted = conn.executemany("DELETE FROM transactions WHERE id = ?", ids).rowcount
    conn.executemany("UPDATE transactions SET plaid_match = NULL WHERE plaid_match = ?", ids)
    transfers.flag_rows(conn, released)
    return deleted


def _current_values(accounts: list[dict], links: dict[str, Link]) -> Iterator[tuple[Link, int]]:
    """(link, Plaid's `current` in cents) for each linked account Plaid gave a current value for."""
    for account in accounts:
        link = links.get(account["account_id"])
        current = (account.get("balances") or {}).get("current")
        if link is not None and current is not None:
            yield link, cents(current)


def _missing_balances(plaid: Plaid, item: Item, accounts: list[dict], links: dict[str, Link]) -> list[dict]:
    """/transactions/sync lists only the accounts it has transactions for, so a linked account with
    none (an IRA, an unused card) gets no balance from it. For those, /accounts/get's cached
    balances (free; the sync's own stay as they are). Asks nothing when the sync gave them all."""
    given = {link.plaid_account_id for link, _ in _current_values(accounts, links)}
    if links.keys() <= given:
        return []
    return [a for a in plaid.get_accounts(item.access_token)["accounts"] if a["account_id"] not in given]


def _store_balances(conn: sqlite3.Connection, accounts: list[dict], links: dict[str, Link], today: date) -> int:
    """Today's balance for each linked account Plaid gave one for (a card's `current` is what's
    owed: stored negative, as on the Accounts page). Returns how many were written."""
    types = {r["id"]: r["type"] for r in db.list_accounts(conn)}
    written = 0
    for link, current in _current_values(accounts, links):
        db.set_balance(conn, link.account_id, today, balances.stored_cents(types[link.account_id], current))
        written += 1
    return written


def _store_pending(conn: sqlite3.Connection, txns: Iterable[dict], links: dict[str, Link],
                   start: date | None = None) -> None:
    """Pending rows of linked accounts, from the tracking start (`start`) on, into plaid_pending (a
    changed one replaces what's there); a posted row clears its own id there and the pending row it
    names, if Plaid hasn't removed it yet."""
    for txn in txns:
        if txn.get("pending"):
            link = links.get(txn["account_id"])
            if link is None:
                continue
            _, day, amount, description, category, confidence = _row(txn)
            if start is not None and day < start:
                continue
            conn.execute(
                "INSERT OR REPLACE INTO plaid_pending (transaction_id, account_id, date, amount_cents, description,"
                " plaid_category, plaid_confidence) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (txn["transaction_id"], link.account_id, day.isoformat(), amount, description, category, confidence),
            )
        else:
            gone = [txn["transaction_id"]] + ([txn["pending_transaction_id"]] if txn.get("pending_transaction_id") else [])
            conn.executemany("DELETE FROM plaid_pending WHERE transaction_id = ?", [(t,) for t in gone])


def pending_cents(conn: sqlite3.Connection) -> dict[int, int]:
    """Each app account's pending rows added up (our sign), as of its login's last sync; accounts
    with none are left out."""
    return {
        account_id: total
        for account_id, total in conn.execute(
            "SELECT account_id, SUM(amount_cents) FROM plaid_pending GROUP BY account_id ORDER BY account_id")
    }


def sync_transactions(conn: sqlite3.Connection, plaid: Plaid, item: Item, today: date, now: datetime) -> SyncResult:
    """Bring one Item's transactions and balances up to date (see the module docstring). Raises
    PlaidError, having written nothing, when Plaid can't be read; recording that is the caller's."""
    changes = _read_changes(plaid, item)  # nothing is written until every page is in
    links = {link.plaid_account_id: link for link in list_links(conn, item.item_id)}
    accounts = changes.accounts + _missing_balances(plaid, item, changes.accounts, links)  # and every balance

    def posted(txns: list[dict]) -> list[tuple[dict, Link]]:
        return [(t, links[t["account_id"]]) for t in txns if not t.get("pending") and t["account_id"] in links]

    batch_id = db.unique_batch_id(conn, f"{PLAID_BATCH_PREFIX}{now:%Y%m%dT%H%M%S}-{item.institution}")
    start = tracking_from(conn)
    added = modified = 0
    # db.set_balance commits inside this block. That's safe: everything here is idempotent, so a
    # failure after it repeats harmlessly on the next sync, which starts from the old cursor.
    with conn:
        for txn, link in posted(changes.added):
            added += _insert(conn, txn, link, batch_id, start)
        for txn, link in posted(changes.modified):
            if _update(conn, txn, start):
                modified += 1
            else:  # not stored yet: it's new to us, cutover rules and all
                added += _insert(conn, txn, link, batch_id, start)
        removed = _remove(conn, changes.removed)
        conn.executemany("DELETE FROM plaid_pending WHERE transaction_id = ?", [(t,) for t in changes.removed])
        _store_pending(conn, changes.added + changes.modified, links, start)
        transfers.flag_transfers(conn, batch_id)
        snapshots = _store_balances(conn, accounts, links, today)
        conn.execute(
            "UPDATE plaid_items SET cursor = ?, last_synced = ?, last_error = NULL WHERE item_id = ?",
            (changes.next_cursor, now.isoformat(timespec="seconds"), item.item_id),
        )
    return SyncResult(item.institution, added, modified, removed, snapshots, history_pending=changes.history_pending)


# --- Investments, and syncing every Item -------------------------------------------------------


UNKNOWN_SECURITY = "Unknown security"  # a holding whose security has no name or ticker (or isn't listed)


def _holding_rows(response: dict, links: dict[str, Link]) -> dict[int, list[dict]]:
    """/investments/holdings/get's holdings of linked accounts, joined to the same response's
    securities by security_id: app account id → rows for db.replace_holdings. Money to cents goes
    through `cents` (no float rounding); a missing cost basis stays None. A holding in another
    currency (Plaid's iso code other than USD, or only an unofficial one, as crypto has) is skipped:
    the app adds up dollars only."""
    securities = {s["security_id"]: s for s in response.get("securities") or []}
    by_account: dict[int, list[dict]] = {}
    for h in response.get("holdings") or []:
        link = links.get(h["account_id"])
        if link is None or (h.get("iso_currency_code") or "") != "USD":
            continue
        security = securities.get(h["security_id"], {})
        symbol = security.get("ticker_symbol") or None
        price_as_of = h.get("institution_price_as_of")
        value = h.get("institution_value")
        by_account.setdefault(link.account_id, []).append({
            "security_key": h["security_id"],
            "symbol": symbol,
            "name": security.get("name") or symbol or UNKNOWN_SECURITY,
            "security_type": security.get("type") or None,
            "qty": h.get("quantity"),
            "price": h.get("institution_price"),
            "price_as_of": price_as_of.isoformat() if isinstance(price_as_of, date) else price_as_of,
            "value_cents": None if value is None else cents(value),
            "cost_basis_cents": None if h.get("cost_basis") is None else cents(h["cost_basis"]),
        })
    return by_account


def sync_investments(conn: sqlite3.Connection, plaid: Plaid, item: Item, today: date, now: datetime) -> SyncResult:
    """Today's value of each linked investment account (Edward Jones), from /investments/holdings/get:
    Plaid's `current`, stored as it is; and what each holds, as today's snapshot (a second sync on
    the same day replaces it). An account the response lists no holdings for keeps its last
    snapshot. Raises PlaidError, having written nothing, when Plaid can't be read; recording that
    is the caller's."""
    response = plaid.investments_holdings(item.access_token)  # nothing is written until it's in
    links = {link.plaid_account_id: link for link in list_links(conn, item.item_id)}
    holding_rows = _holding_rows(response, links)
    written = held = 0
    with conn:  # db.set_balance commits inside, which is safe: a value for the day just replaces it
        for link, value in _current_values(response["accounts"], links):
            db.set_balance(conn, link.account_id, today, value)
            written += 1
        for account_id, rows in holding_rows.items():
            held += db.replace_holdings(conn, account_id, today, "plaid", rows)
        conn.execute(
            "UPDATE plaid_items SET last_synced = ?, last_error = NULL WHERE item_id = ?",
            (now.isoformat(timespec="seconds"), item.item_id),
        )
    return SyncResult(item.institution, 0, 0, 0, written, holdings=held)


# An investment transaction is money moved into or out of the account when its (type, subtype) is
# here; anything else (a trade, a dividend, a subtype Plaid adds later) is skipped. The value says
# how its amount becomes cents into the account: "negated" is Plaid's amount negated (its sign is
# the cash's: negative is money in); "in" and "out" are +abs and -abs, for a 401k's contribution that
# buys a fund directly and its distribution, where the sign is the trade's.
DEPOSIT_KINDS: dict[tuple[str, str], str] = {
    **{(type_, subtype): "negated"
       for type_ in ("cash", "transfer")
       for subtype in ("contribution", "deposit", "transfer", "withdrawal", "distribution")},
    ("buy", "contribution"): "in",
    ("sell", "distribution"): "out",
}
DEPOSIT_HISTORY_DAYS = 730  # the first fetch reaches two years back (Plaid keeps 24 months)
DEPOSIT_OVERLAP_DAYS = 30  # later fetches read again this far before the last one reached
DEPOSIT_PAGE = 500  # /investments/transactions/get's most per page


def _investment_links(conn: sqlite3.Connection, item_id: str) -> dict[str, int]:
    """Plaid account id → app account id, for the Item's links to investment-type app accounts
    (hidden ones too: a hidden account keeps syncing)."""
    rows = conn.execute(
        "SELECT p.plaid_account_id, p.account_id FROM plaid_accounts p JOIN accounts a ON a.id = p.account_id"
        " WHERE p.item_id = ? AND a.type = 'investment'",
        (item_id,),
    )
    return {plaid_account_id: account_id for plaid_account_id, account_id in rows}


def _deposits_start(conn: sqlite3.Connection, item: Item, today: date) -> date:
    """Two years back on a first fetch; else 30 days before the last one reached, never further back;
    and never before the tracking start."""
    (through,) = conn.execute("SELECT deposits_through FROM plaid_items WHERE item_id = ?", (item.item_id,)).fetchone()
    earliest = today - timedelta(days=DEPOSIT_HISTORY_DAYS)
    if (start := tracking_from(conn)) is not None:
        earliest = max(earliest, start)
    if through is None:
        return earliest
    return max(date.fromisoformat(through) - timedelta(days=DEPOSIT_OVERLAP_DAYS), earliest)


def _read_investment_transactions(plaid: Plaid, item: Item, start: date, end: date) -> list[dict]:
    """Every page of /investments/transactions/get for start..end. A bank login's investments came
    after Link (consented, not initialized), so it asks with async_update."""
    txns: list[dict] = []
    offset = 0
    while True:
        page = plaid.investments_transactions(item.access_token, start, end, offset=offset, count=DEPOSIT_PAGE,
                                              async_update=item.product == "transactions")
        txns += page["investment_transactions"]
        offset += DEPOSIT_PAGE
        if offset >= page["total_investment_transactions"]:
            return txns


def _deposit_cents(t: dict) -> int | None:
    """An investment transaction's cents into the account (DEPOSIT_KINDS), or None when it isn't
    money moved in or out, or has no amount."""
    kind = DEPOSIT_KINDS.get((t.get("type"), t.get("subtype")))
    if kind is None or t.get("amount") is None:
        return None
    amount = cents(t["amount"])
    return {"negated": -amount, "in": abs(amount), "out": -abs(amount)}[kind]


def sync_deposits(conn: sqlite3.Connection, plaid: Plaid, item: Item, today: date) -> int:
    """Store the money moved into or out of the Item's linked investment accounts (see the module
    docstring): each such transaction's cents come from DEPOSIT_KINDS, so money in is positive,
    and one fetched again replaces itself. Returns how many were written. Raises PlaidError, having
    written nothing, when Plaid can't be read; recording that is the caller's."""
    links = _investment_links(conn, item.item_id)
    txns = _read_investment_transactions(plaid, item, _deposits_start(conn, item, today), today)  # every page first
    rows = [
        (t["investment_transaction_id"], links[t["account_id"]], date.fromisoformat(str(t["date"])).isoformat(),
         into, t["type"], t["subtype"], t.get("name"))
        for t in txns
        if t.get("account_id") in links and (into := _deposit_cents(t)) is not None
    ]
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO investment_deposits"
            " (investment_transaction_id, account_id, date, cents, type, subtype, name) VALUES (?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.execute("UPDATE plaid_items SET deposits_through = ? WHERE item_id = ?", (today.isoformat(), item.item_id))
    return len(rows)


def _with_deposits(conn: sqlite3.Connection, plaid: Plaid, item: Item, today: date, result: SyncResult) -> SyncResult:
    """An Item's result once its deposits are synced, if it links an investment account. An error
    there (PRODUCT_NOT_READY while Plaid fetches a bank login's investments, or any other) is the
    result's deposits_error, kept as sync_all keeps an Item's: Plaid's code, or another error's
    class name, never its text. The Item itself synced, so its last_error stays as it is."""
    if not _investment_links(conn, item.item_id):
        return result
    try:
        return replace(result, deposits=sync_deposits(conn, plaid, item, today))
    except Exception as error:  # sync_deposits wrote nothing; the next sync asks again
        return replace(result, deposits_error=error.code if isinstance(error, PlaidError) else type(error).__name__)


def load_deposits(conn: sqlite3.Connection) -> pd.DataFrame:
    """Every stored deposit, oldest first: date (datetime.date), cents (int64, into the account
    positive) and account_id (int64)."""
    rows = conn.execute(
        "SELECT date, cents, account_id FROM investment_deposits ORDER BY date, investment_transaction_id"
    ).fetchall()
    return pd.DataFrame({
        "date": [date.fromisoformat(day) for day, _, _ in rows],
        "cents": pd.Series([c for _, c, _ in rows], dtype="int64"),
        "account_id": pd.Series([a for _, _, a in rows], dtype="int64"),
    })


def deposits_from_plaid(conn: sqlite3.Connection) -> set[int]:
    """The investment-type app accounts linked to an Item whose deposits have come in at least once
    (`deposits_through` set), even if there were none to store."""
    rows = conn.execute(
        "SELECT p.account_id FROM plaid_accounts p JOIN accounts a ON a.id = p.account_id"
        " JOIN plaid_items i ON i.item_id = p.item_id"
        " WHERE a.type = 'investment' AND i.deposits_through IS NOT NULL"
    )
    return {account_id for (account_id,) in rows}


_SYNC_BY_PRODUCT = {"transactions": sync_transactions, "investments": sync_investments}
LOGIN_REQUIRED = "ITEM_LOGIN_REQUIRED"  # the bank wants the user to log in again (Reconnect)
NETWORK = "NETWORK"  # plaid_client's code for Plaid not answering in time
INVALID_API_KEYS = "INVALID_API_KEYS"  # Plaid doesn't take the app's keys (Change Plaid keys)


def sync_all(
    conn: sqlite3.Connection, plaid: Plaid, today: date | None = None, now: datetime | None = None
) -> list[SyncResult]:
    """Sync every stored Item by its product, in the order they were added; `today` is `now`'s day
    unless given. An Item Plaid fails on keeps its error code in `last_error` (its cursor and last
    sync stay as they were, so the next sync starts from the same place) and gets a result with
    that `error`; the rest still sync. Any other error on an Item (a bug, or an answer missing a
    field) is kept the same way under its class name, never its text, which could quote a request.
    Except when Plaid can't be reached: the network is down, so the Items after it aren't tried
    (each would wait out its own timeout) and are left as they were, with NETWORK results that
    name them. After an Item's own sync works, its deposits sync too when it links an investment
    account. Any error there, NETWORK included, is kept the same way (Plaid's code, or the class
    name) as only that result's `deposits_error`: never the Item's `last_error` or the result's
    `error`, and the Items after it still sync."""
    now = now or datetime.now()
    today = today or now.date()
    results = []
    offline = False
    for item in list_items(conn):
        if offline:
            results.append(SyncResult(item.institution, 0, 0, 0, 0, error=NETWORK))
            continue
        try:
            result = _SYNC_BY_PRODUCT[item.product](conn, plaid, item, today, now)
        except Exception as error:  # the sync wrote nothing it can't repeat (see sync_transactions)
            code = error.code if isinstance(error, PlaidError) else type(error).__name__
            with conn:
                conn.execute("UPDATE plaid_items SET last_error = ? WHERE item_id = ?", (code, item.item_id))
            results.append(SyncResult(item.institution, 0, 0, 0, 0, error=code))
            offline = code == NETWORK
            continue
        results.append(_with_deposits(conn, plaid, item, today, result))
    return results


UP_TO_DATE = "Up to date with Plaid."
DEPOSITS_NOT_READY = "PRODUCT_NOT_READY"  # a bank login's investments still being fetched: not worth a line
OFFLINE = "Couldn't reach Plaid, so nothing was synced. Showing what's saved."


def banks(names: Iterable[str]) -> str:
    """Bank names in a sentence, each once, in order: "Wells Fargo", "A and B", "A, B and C"."""
    names = list(dict.fromkeys(names))
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} and {names[-1]}"


def _offline_line(results: list[SyncResult]) -> str:
    """The one line for Plaid being unreachable: nothing synced, or which banks didn't when others did."""
    if not any(r.error is None for r in results):
        return OFFLINE
    named = banks(r.institution for r in results if r.error == NETWORK)
    return f"Couldn't reach Plaid, so {named} didn't sync. Showing what's saved."


def _keys_line(results: list[SyncResult]) -> str:
    """The one line for Plaid refusing the keys: which banks didn't sync, and where to paste the keys
    again. Not "it'll try again next launch": with the same keys it would fail the same."""
    named = banks(r.institution for r in results if r.error == INVALID_API_KEYS)
    return (f"Plaid didn't accept your keys ({INVALID_API_KEYS}), so {named} didn't sync. Paste them again under "
            "Change Plaid keys on the Accounts page.")


def describe(results: list[SyncResult]) -> list[tuple[str, str]]:
    """What a sync_all did, as (text, kind) lines for theme.set_flash, in the order the Items
    synced: a note for each Item with new transactions, a note for each whose history Plaid is
    still fetching (a first sync often brings nothing yet), a note for each that synced but
    couldn't get its investment deposits (not for PRODUCT_NOT_READY: Plaid is still fetching them,
    and the next sync asks again), and a warning for each that failed (Plaid being unreachable, or
    refusing the keys, is said once, however many Items it stopped). With none of these, one note
    that all is up to date; with no Items, nothing."""
    lines: list[tuple[str, str]] = []
    said_offline = said_keys = False
    for result in results:
        if result.error is None:
            if result.added:
                noun = "transaction" if result.added == 1 else "transactions"
                lines.append((f"Synced {result.institution}: {result.added} new {noun}.", "note"))
            if result.history_pending:
                lines.append((f"Plaid is still fetching {result.institution}'s history. "
                              "It'll arrive on a later sync.", "note"))
            if result.deposits_error is not None and result.deposits_error != DEPOSITS_NOT_READY:
                lines.append((f"Couldn't get {result.institution}'s investment deposits from Plaid "
                              f"({result.deposits_error}).", "note"))
        elif result.error == NETWORK:
            if not said_offline:
                lines.append((_offline_line(results), "warn"))
                said_offline = True
        elif result.error == LOGIN_REQUIRED:  # Reconnect is on its cards, or with its matching form
            lines.append((f"{result.institution} needs you to log in again: use Reconnect on the Accounts page.", "warn"))
        elif result.error == INVALID_API_KEYS:  # Change Plaid keys opens on the Accounts page
            if not said_keys:
                lines.append((_keys_line(results), "warn"))
                said_keys = True
        else:
            lines.append((f"{result.institution} didn't sync ({result.error}). It'll try again next launch.", "warn"))
    if results and not lines:
        return [(UP_TO_DATE, "note")]
    return lines


def sync_messages(
    conn: sqlite3.Connection, plaid: Plaid, today: date | None = None, now: datetime | None = None
) -> list[tuple[str, str]]:
    """sync_all, as the lines a page shows (describe): what Sync now and the launch sync both run.
    An error sync_all doesn't handle itself (one outside any Item's sync, such as reading the
    stored Items) becomes one warning that names only its class, never its text, which could quote
    a request. Items synced before it stay synced."""
    try:
        return describe(sync_all(conn, plaid, today, now))
    except Exception as error:
        return [(f"Plaid sync stopped on an unexpected error ({type(error).__name__}). Showing what's saved.", "warn")]


# --- Removing every connection -----------------------------------------------------------------

ITEM_NOT_FOUND = "ITEM_NOT_FOUND"  # Plaid has no such Item: it was removed already


def remove_items(conn: sqlite3.Connection, plaid: Plaid) -> list[tuple[str, str | None]]:
    """Remove every stored Item at Plaid (/item/remove), in the order they were added: deleting
    only the database's rows would leave each one live, and billed. Returns (institution, error)
    for each Item: None once it's gone (ITEM_NOT_FOUND too: it was removed already), else Plaid's
    error code, or another error's class name, never its text, which could quote a request. After
    a failure the rest are still tried, except when Plaid can't be reached (NETWORK), as in
    sync_all: the Items after it aren't tried (each would wait out its own timeout, and one failure
    already means nothing is deleted) and get NETWORK too. The database is left as it was."""
    results: list[tuple[str, str | None]] = []
    offline = False
    for item in list_items(conn):
        if offline:
            results.append((item.institution, NETWORK))
            continue
        try:
            plaid.remove_item(item.access_token)
        except PlaidError as error:
            results.append((item.institution, None if error.code == ITEM_NOT_FOUND else error.code))
        except Exception as error:
            results.append((item.institution, type(error).__name__))
        else:
            results.append((item.institution, None))
        offline = results[-1][1] == NETWORK
    return results


# --- Deleting one account ----------------------------------------------------------------------


def delete_account(conn: sqlite3.Connection, plaid: Plaid | None, account_id: int) -> str | None:
    """Delete an app account and everything stored for it (db.delete_account), for its card's ⚙.
    Its link goes, so later syncs ignore its Plaid account, and the rest of its login keeps syncing.
    When it's the only account linked on its login, the login is removed at Plaid first
    (/item/remove), so it's never left connected, and billed, with nothing linked to it; then the
    account, the Item and a pending reconnection of that Item go in one transaction. Returns the
    institution of the login it removed, else None.

    Raises ValueError for an account that doesn't exist, or "Plaid keys are needed…" when the login
    must be removed and there's no Plaid to ask; Plaid's own error (PlaidError) propagates. Either
    way nothing is deleted. A login Plaid has already forgotten (ITEM_NOT_FOUND) counts as removed."""
    from money import plaid_link  # here, not at the top: plaid_link imports this module

    if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is None:
        raise ValueError(f"No account with id {account_id}.")
    link = next((link for link in list_links(conn) if link.account_id == account_id), None)
    item = None
    if link is not None and [other.account_id for other in list_links(conn, link.item_id)] == [account_id]:
        item = next(i for i in list_items(conn) if i.item_id == link.item_id)
        if plaid is None:
            raise ValueError(f"Plaid keys are needed to disconnect {item.institution}.")
        try:
            plaid.remove_item(item.access_token)
        except PlaidError as error:
            if error.code != ITEM_NOT_FOUND:
                raise
    with conn:
        db.delete_account_rows(conn, account_id)
        if item is not None:
            conn.execute("DELETE FROM plaid_items WHERE item_id = ?", (item.item_id,))
            pending = plaid_link.pending_link(conn)
            if pending is not None and pending.get("item_id") == item.item_id:
                conn.execute("DELETE FROM meta WHERE key = ?", (plaid_link.PENDING_LINK,))
    return item.institution if item is not None else None
