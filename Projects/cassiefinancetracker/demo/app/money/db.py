"""SQLite storage: paths, schema, connection, and the small set of reads/writes the app needs.

Which database: the file `MONEY_DB` names, when it's set (tests, the demo, a dev or scratch DB).
Without it the app is in workspace mode, with two databases under `data/`:
- Real, `data/money.db`: the user's own banks, through Plaid Production.
- Practice, `data/practice.db`: Plaid Sandbox's test bank, where nothing is real.

The current workspace lives in a ContextVar. It starts as Real in every thread that hasn't picked
one, so scripts and tools that never pick one use `data/money.db`, as they always have.

Accounts (money/auth.py): once a run has signed in (`use_account`), the workspaces are that account's
files instead, `data/accounts/<id>/money.db` and `practice.db`, beside its `settings.db`, all
encrypted with SQLCipher under the account's data key. `connect` opens any file inside the account's
folder with the key. Everything else (MONEY_DB: tests, the demos, scratch DBs) is plain sqlite3, and
the web demo runs without sqlcipher3 installed. Catch `db.Error` / `db.IntegrityError`, which cover
both drivers, never `sqlite3.Error`.
"""

from __future__ import annotations

import numbers
import os
import re
import sqlite3
from contextlib import closing
from contextvars import ContextVar
from datetime import date, datetime
from pathlib import Path

try:  # not in the web demo's browser (Pyodide), which never opens an account
    from sqlcipher3 import dbapi2 as _cipher
except ImportError:  # pragma: no cover
    _cipher = None

import pandas as pd

from money import transfers
from money.account_colors import ACCOUNT_COLORS

PROJECT_ROOT = Path(__file__).resolve().parent.parent
ACCOUNT_TYPES = ("checking", "savings", "credit", "investment")

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id          INTEGER PRIMARY KEY,
    institution TEXT NOT NULL,
    name        TEXT NOT NULL UNIQUE,
    type        TEXT NOT NULL CHECK (type IN ('checking','savings','credit','investment')),
    source      TEXT NOT NULL CHECK (source IN ('csv','plaid','statement')),
    color       TEXT,                       -- a money/account_colors.py name; NULL = the type's default
    hidden      INTEGER NOT NULL DEFAULT 0  -- 1 = the user hid it; it keeps syncing and nothing is deleted
);

CREATE TABLE IF NOT EXISTS transactions (
    id              TEXT PRIMARY KEY,
    account_id      INTEGER NOT NULL REFERENCES accounts(id),
    date            TEXT NOT NULL,              -- ISO YYYY-MM-DD
    amount_cents    INTEGER NOT NULL,           -- debits negative
    raw_description TEXT NOT NULL,
    merchant        TEXT,
    category        TEXT,
    category_source TEXT CHECK (category_source IN ('rule','claude','user','plaid')),
    is_transfer     INTEGER NOT NULL DEFAULT 0,
    transfer_pair   TEXT,                       -- the other half, when flagged by amount pairing
    transfer_source TEXT CHECK (transfer_source IN ('pattern','pair','user')),  -- why is_transfer is set
    rules_checked   INTEGER NOT NULL DEFAULT 0, -- 1 once category rules have looked at this row
    plaid_category  TEXT,                       -- Plaid's personal_finance_category: detailed, else primary
    plaid_confidence TEXT,                      -- its confidence_level; NULL on rows synced before it was kept
    plaid_match     TEXT,                       -- on a CSV row: plaid:<id> of the Plaid row it stands in for (cutover day); that row isn't stored
    import_batch    TEXT NOT NULL,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS transactions_date ON transactions(date);
CREATE INDEX IF NOT EXISTS transactions_batch ON transactions(import_batch);

CREATE TABLE IF NOT EXISTS rules (
    id         INTEGER PRIMARY KEY,
    match_type TEXT NOT NULL CHECK (match_type IN ('exact','contains','regex')),
    pattern    TEXT NOT NULL,
    merchant   TEXT,
    category   TEXT NOT NULL,
    direction  TEXT NOT NULL DEFAULT 'any' CHECK (direction IN ('any','in','out')),
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Small app settings, e.g. which version of the category rules was last applied.
CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

-- Balances the user enters: a bank account's end-of-day balance (every other day is worked out
-- from its transactions; money/balances.py), or an investment account's value on that day.
-- Credit cards store what's owed as a negative amount.
CREATE TABLE IF NOT EXISTS balances (
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    as_of       TEXT NOT NULL,
    value_cents INTEGER NOT NULL,
    PRIMARY KEY (account_id, as_of)
);

-- Plaid connections (Items) and the app account each Plaid account feeds (money/plaid_sync.py).
-- Access tokens live here; this file never leaves the PC.
CREATE TABLE IF NOT EXISTS plaid_items (
    item_id      TEXT PRIMARY KEY,
    institution  TEXT NOT NULL,
    access_token TEXT NOT NULL,
    product      TEXT NOT NULL CHECK (product IN ('transactions','investments')),
    cursor       TEXT,                          -- /transactions/sync's next_cursor; NULL = from the start
    last_synced  TEXT,
    last_error   TEXT,
    deposits_through TEXT                       -- ISO date the last successful deposits fetch reached; NULL = never
);

CREATE TABLE IF NOT EXISTS plaid_accounts (
    plaid_account_id TEXT PRIMARY KEY,
    item_id          TEXT NOT NULL REFERENCES plaid_items(item_id),
    account_id       INTEGER NOT NULL UNIQUE REFERENCES accounts(id),
    cutover          TEXT                       -- ISO date of the last CSV row; NULL = take all history
);

-- Plaid's pending transactions of linked accounts, kept apart from `transactions` until they post
-- (a posted row then takes the pending one's place). Checking and savings balances count them
-- (money/balances.py), and the Overview's totals (money/pending.py). Since 2026-12-14.
CREATE TABLE IF NOT EXISTS plaid_pending (
    transaction_id TEXT PRIMARY KEY,                -- Plaid's, without the plaid: prefix
    account_id     INTEGER NOT NULL REFERENCES accounts(id),
    date           TEXT NOT NULL,                   -- ISO YYYY-MM-DD
    amount_cents   INTEGER NOT NULL,                -- our sign: money in positive
    description    TEXT NOT NULL,
    plaid_category   TEXT,                          -- as transactions' (money/pending.py files the row by it)
    plaid_confidence TEXT
);

CREATE TABLE IF NOT EXISTS investment_deposits (   -- money into or out of an investment account, from Plaid
    investment_transaction_id TEXT PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    date       TEXT NOT NULL,                       -- ISO YYYY-MM-DD
    cents      INTEGER NOT NULL,                    -- into the account positive: Plaid's amount, negated
    type       TEXT NOT NULL,
    subtype    TEXT NOT NULL,
    name       TEXT
);

-- What an investment account held on a day: one row per security, a snapshot per day (each sync's
-- from Plaid's /investments/holdings/get; plaid_sync.sync_investments). The first six columns are
-- the first schema's; the rest came with holdings from Plaid (2026-12-13), so an older database gains
-- them nullable (init_schema), and replace_holdings always fills security_key and source. The unique
-- key (account_id, as_of, security_key) is an index init_schema makes, after those columns exist.
CREATE TABLE IF NOT EXISTS holdings (
    account_id  INTEGER NOT NULL REFERENCES accounts(id),
    as_of       TEXT NOT NULL,              -- ISO day of the snapshot
    symbol      TEXT,                       -- ticker; NULL when Plaid has none
    name        TEXT,
    qty         REAL,
    value_cents INTEGER,
    security_key     TEXT,                  -- Plaid's security_id
    security_type    TEXT,                  -- Plaid's type: equity, etf, mutual fund, cash, ...
    price            REAL,                  -- per unit, in dollars (fractions of a cent are real here)
    price_as_of      TEXT,                  -- the day the institution priced it, when Plaid says
    cost_basis_cents INTEGER,               -- NULL when unknown
    source           TEXT                   -- 'plaid' (and later 'statement')
);
"""


Error: tuple[type[Exception], ...] = (sqlite3.Error,) + ((_cipher.Error,) if _cipher else ())
IntegrityError: tuple[type[Exception], ...] = (sqlite3.IntegrityError,) + ((_cipher.IntegrityError,) if _cipher else ())

DATA_DIR = PROJECT_ROOT / "data"
REAL_DB_PATH = DATA_DIR / "money.db"  # without an account: the plain files of before 2026-12-15
WORKSPACES: tuple[str, ...] = ("real", "practice")
WORKSPACE_FILES = {"real": "money.db", "practice": "practice.db"}
_workspace: ContextVar[str] = ContextVar("workspace", default="real")
_account: ContextVar[tuple[str, bytes] | None] = ContextVar("account", default=None)


def accounts_dir() -> Path:
    return DATA_DIR / "accounts"


def account_dir(account_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{16}", account_id):
        raise ValueError(f'"{account_id}" is not an account id.')
    return accounts_dir() / account_id


def use_account(account_id: str | None, key: bytes | None = None) -> None:
    """Open the signed-in account's files from now on, in this thread (its context) only; None for
    none (the plain files, as before accounts)."""
    if account_id is None:
        _account.set(None)
        return
    account_dir(account_id)  # checks the id
    if not key or len(key) != 32:
        raise ValueError("An account needs its 32-byte key.")
    _account.set((account_id, key))


def current_account() -> str | None:
    found = _account.get()
    return found[0] if found else None


def settings_path() -> Path:
    """The signed-in account's settings.db (its Plaid keys, its own rules). Raises without one."""
    found = _account.get()
    if found is None:
        raise RuntimeError("No account is signed in.")
    return account_dir(found[0]) / "settings.db"


def key_for(path: Path) -> bytes | None:
    """The account's key when `path` is one of the signed-in account's files."""
    found = _account.get()
    if found is None:
        return None
    folder = account_dir(found[0]).resolve()
    return found[1] if folder in Path(path).resolve().parents else None


def _check_workspace(name: str) -> None:
    if name not in WORKSPACES:
        raise ValueError(f'"{name}" is not a workspace. Use one of: {", ".join(WORKSPACES)}.')


def workspace_path(name: str) -> Path:
    """A workspace's database file. It reads DATA_DIR and REAL_DB_PATH when called, so a test that
    points them elsewhere moves both workspaces."""
    _check_workspace(name)
    found = _account.get()
    if found is not None:
        return account_dir(found[0]) / WORKSPACE_FILES[name]
    return REAL_DB_PATH if name == "real" else DATA_DIR / "practice.db"


def use_workspace(name: str) -> None:
    """Make `name` the current workspace, for this thread (its context) only."""
    _check_workspace(name)
    _workspace.set(name)


def current_workspace() -> str:
    """The workspace this thread picked, or "real" if it hasn't picked one."""
    return _workspace.get()


def workspace_mode() -> bool:
    """True when MONEY_DB is unset or empty: the current workspace decides the database."""
    return not os.environ.get("MONEY_DB")


def default_db_path() -> Path:
    """MONEY_DB if set (tests, the demo, a dev DB), else the current workspace's file."""
    override = os.environ.get("MONEY_DB")
    return Path(override) if override else workspace_path(current_workspace())


def open_raw(path: Path | str, key: bytes | None = None, readonly: bool = False) -> sqlite3.Connection:
    """A connection with rows by name and nothing else: no schema. With `key`, an encrypted
    (SQLCipher) one, checked at once: a wrong key, or a file that isn't encrypted with it, raises
    one of `Error`. `readonly` never creates a missing file."""
    if str(path) == ":memory:":
        target, uri = ":memory:", False
    elif readonly:
        target, uri = f"{Path(path).resolve().as_uri()}?mode=ro", True
    else:
        target, uri = str(path), False
    if key is None:
        conn = sqlite3.connect(target, uri=uri)
        conn.row_factory = sqlite3.Row
        return conn
    if _cipher is None:  # pragma: no cover
        raise RuntimeError("sqlcipher3 isn't installed: run money.cmd once to install it.")
    conn = _cipher.connect(target, uri=uri)
    try:
        conn.execute("PRAGMA cipher_log_level = NONE")  # a wrong key is an exception, not stderr lines
        conn.execute(f"PRAGMA key = \"x'{key.hex()}'\"")  # a raw key: no KDF on every connect
        conn.execute("SELECT count(*) FROM sqlite_master").fetchone()
    except BaseException:
        conn.close()
        raise
    conn.row_factory = _cipher.Row
    return conn


def encrypt_copy(source: Path, target: Path, key: bytes) -> None:
    """Copy the plain database `source` into a new encrypted one at `target` (SQLCipher's
    sqlcipher_export), then check every table has as many rows in both. Raises RuntimeError when
    they differ or `target` exists; the source is never changed."""
    if _cipher is None:  # pragma: no cover
        raise RuntimeError("sqlcipher3 isn't installed: run money.cmd once to install it.")
    if target.exists():
        raise RuntimeError(f"{target.name} is there already.")
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = _cipher.connect(str(source))
    try:
        conn.execute(f"ATTACH DATABASE ? AS encrypted KEY \"x'{key.hex()}'\"", (str(target),))
        conn.execute("SELECT sqlcipher_export('encrypted')")
        conn.execute("DETACH DATABASE encrypted")
    finally:
        conn.close()
    with closing(open_raw(source, readonly=True)) as plain, closing(open_raw(target, key)) as copy:
        tables = [r[0] for r in plain.execute("SELECT name FROM sqlite_master WHERE type = 'table'"
                                              " AND name NOT LIKE 'sqlite_%'")]
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            want = plain.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
            got = copy.execute(f"SELECT count(*) FROM {quoted}").fetchone()[0]
            if want != got:
                raise RuntimeError(f"The encrypted copy of {source.name} lost rows in {table}.")


def connect(path: Path | None = None) -> sqlite3.Connection:
    """The database at `path` (default: MONEY_DB, else the current workspace's), with the schema.
    One of the signed-in account's files opens encrypted with its key."""
    path = Path(path) if path is not None else default_db_path()
    key = key_for(path) if str(path) != ":memory:" else None
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = open_raw(path, key)
    conn.execute("PRAGMA foreign_keys = ON")
    init_schema(conn)
    return conn


def init_schema(conn: sqlite3.Connection) -> None:
    had_pending = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plaid_pending'").fetchone()
    had_items = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'plaid_items'").fetchone()
    conn.executescript(SCHEMA)
    if had_items and not had_pending:
        # Syncs before plaid_pending skipped pending rows, and a cursor never goes back to them: every
        # Item reads its history again once (safe: a re-read stores nothing twice), bringing them in.
        with conn:
            conn.execute("UPDATE plaid_items SET cursor = NULL")
    added = {  # columns added after the first schema; older databases gain them here
        "accounts": {"color": "TEXT", "hidden": "INTEGER NOT NULL DEFAULT 0"},
        "transactions": {
            "transfer_pair": "TEXT",
            "transfer_source": "TEXT CHECK (transfer_source IN ('pattern','pair','user'))",
            "rules_checked": "INTEGER NOT NULL DEFAULT 0",
            "plaid_category": "TEXT",
            "plaid_match": "TEXT",
            "plaid_confidence": "TEXT",
        },
        "rules": {"direction": "TEXT NOT NULL DEFAULT 'any' CHECK (direction IN ('any','in','out'))"},
        "plaid_items": {"deposits_through": "TEXT"},
        "plaid_pending": {"plaid_category": "TEXT", "plaid_confidence": "TEXT"},
        "holdings": {
            "security_key": "TEXT", "security_type": "TEXT", "price": "REAL", "price_as_of": "TEXT",
            "cost_basis_cents": "INTEGER", "source": "TEXT",
        },
    }
    with conn:
        for table, new_columns in added.items():
            columns = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
            for name, decl in new_columns.items():
                if name not in columns:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS holdings_key ON holdings(account_id, as_of, security_key)")
        # The insights table (Claude's monthly notes, planned in Phase 1) was never written to and
        # was dropped from the plan on 2026-12-13. Older databases lose it, only while it's empty.
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'insights'").fetchone():
            if conn.execute("SELECT COUNT(*) FROM insights").fetchone()[0] == 0:
                conn.execute("DROP TABLE insights")


def add_account(
    conn: sqlite3.Connection,
    name: str,
    type: str,
    institution: str = "Wells Fargo",
    source: str = "csv",
) -> int:
    try:
        with conn:
            cur = conn.execute(
                "INSERT INTO accounts (institution, name, type, source) VALUES (?, ?, ?, ?)",
                (institution, name, type, source),
            )
    except IntegrityError as err:
        if "UNIQUE" in str(err):
            raise ValueError(f'An account named "{name}" already exists.') from err
        raise ValueError(f'"{type}" is not an account type. Use one of: {", ".join(ACCOUNT_TYPES)}.') from err
    return cur.lastrowid


def list_accounts(conn: sqlite3.Connection, include_hidden: bool = True) -> list[sqlite3.Row]:
    """In the order they were added; include_hidden=False leaves out the accounts the user hid."""
    where = "" if include_hidden else "WHERE hidden = 0 "
    return conn.execute(f"SELECT * FROM accounts {where}ORDER BY id").fetchall()


def set_account_color(conn: sqlite3.Connection, account_id: int, color: str | None) -> None:
    """The colour the user picked for an account (one of ACCOUNT_COLORS); None goes back to its
    type's default (theme.account_color)."""
    if color is not None and color not in ACCOUNT_COLORS:
        raise ValueError(f'"{color}" is not an account colour. Use one of: {", ".join(ACCOUNT_COLORS)}.')
    with conn:
        cur = conn.execute("UPDATE accounts SET color = ? WHERE id = ?", (color, account_id))
    if cur.rowcount == 0:
        raise ValueError(f"No account with id {account_id}.")


def set_account_hidden(conn: sqlite3.Connection, account_id: int, hidden: bool) -> None:
    """Hide an account from the pages that leave hidden ones out, or show it again. Hiding deletes
    nothing, and a hidden account keeps syncing."""
    with conn:
        cur = conn.execute("UPDATE accounts SET hidden = ? WHERE id = ?", (int(bool(hidden)), account_id))
    if cur.rowcount == 0:
        raise ValueError(f"No account with id {account_id}.")


ACCOUNT_TABLES = ("transactions", "balances", "plaid_pending", "investment_deposits", "holdings", "plaid_accounts")  # → accounts(id)


def delete_account_rows(conn: sqlite3.Connection, account_id: int) -> None:
    """delete_account's work, without committing: plaid_sync.delete_account runs it in the same
    transaction as forgetting the account's Plaid login."""
    if conn.execute("SELECT 1 FROM accounts WHERE id = ?", (account_id,)).fetchone() is None:
        raise ValueError(f"No account with id {account_id}.")
    # Another account's half of a transfer paired with one of these rows: it no longer points at a
    # deleted row, and a flag that came only from that pairing goes with it ('pattern' and 'user' stay).
    conn.execute(
        "UPDATE transactions SET transfer_pair = NULL,"
        " is_transfer = CASE WHEN transfer_source = 'pair' THEN 0 ELSE is_transfer END,"
        " transfer_source = CASE WHEN transfer_source = 'pair' THEN NULL ELSE transfer_source END"
        " WHERE account_id != ? AND transfer_pair IN (SELECT id FROM transactions WHERE account_id = ?)",
        (account_id, account_id),
    )
    for table in ACCOUNT_TABLES:
        conn.execute(f"DELETE FROM {table} WHERE account_id = ?", (account_id,))
    conn.execute("DELETE FROM accounts WHERE id = ?", (account_id,))


def delete_account(conn: sqlite3.Connection, account_id: int) -> None:
    """Delete an account and everything stored for it (ACCOUNT_TABLES: its transactions, balances,
    pending rows, Plaid deposits, holdings and Plaid link), in one transaction. Rules and other accounts stay;
    their transfers paired with its rows are unpaired. Its Plaid login (Item) stays too: forgetting
    that is plaid_sync.delete_account's. Raises ValueError for an account that doesn't exist."""
    with conn:
        delete_account_rows(conn, account_id)


TRANSACTION_COLUMNS = [
    "id", "account_id", "account", "account_type", "date", "amount_cents", "raw_description",
    "merchant", "category", "category_source", "is_transfer", "import_batch",
]


def load_transactions(conn: sqlite3.Connection, include_hidden: bool = True) -> pd.DataFrame:
    """Every transaction, newest first; include_hidden=False leaves out hidden accounts' rows."""
    where = "" if include_hidden else "WHERE a.hidden = 0"
    rows = conn.execute(
        f"""
        SELECT t.id, t.account_id, a.name AS account, a.type AS account_type, t.date, t.amount_cents,
               t.raw_description,
               t.merchant, t.category, t.category_source, t.is_transfer, t.import_batch
        FROM transactions t JOIN accounts a ON a.id = t.account_id
        {where}
        ORDER BY t.date DESC, t.id
        """
    ).fetchall()
    df = pd.DataFrame([tuple(r) for r in rows], columns=TRANSACTION_COLUMNS)
    df["date"] = pd.to_datetime(df["date"], format="%Y-%m-%d")
    df["amount_cents"] = df["amount_cents"].astype("int64")
    df["is_transfer"] = df["is_transfer"].astype(bool)
    return df


def unique_batch_id(conn: sqlite3.Connection, base: str) -> str:
    """`base`, or `base#2`, `base#3`, … when a batch of that name already has rows. Transfer flagging
    acts on one batch, so two syncs (or two loads of a test statement) never share one."""
    batch_id, n = base, 1
    while conn.execute("SELECT 1 FROM transactions WHERE import_batch = ? LIMIT 1", (batch_id,)).fetchone():
        n += 1
        batch_id = f"{base}#{n}"
    return batch_id


def account_summaries(conn: sqlite3.Connection) -> dict[int, sqlite3.Row]:
    """account id → (rows, first_date, last_date), for accounts that have transactions."""
    rows = conn.execute(
        "SELECT account_id, COUNT(*) AS rows, MIN(date) AS first_date, MAX(date) AS last_date"
        " FROM transactions GROUP BY account_id"
    ).fetchall()
    return {r["account_id"]: r for r in rows}


def set_category(conn: sqlite3.Connection, txn_id: str, category: str | None) -> None:
    """A user edit. Clearing the category clears its source too."""
    with conn:
        conn.execute(
            "UPDATE transactions SET category = ?, category_source = ? WHERE id = ?",
            (category, "user" if category is not None else None, txn_id),
        )


def set_transfer(conn: sqlite3.Connection, txn_id: str, is_transfer: bool) -> None:
    """A user decision: automatic flagging never changes this row again. Unticking one half of a
    pair releases the other half (and pairs it elsewhere if it can)."""
    with conn:
        if is_transfer:
            conn.execute("UPDATE transactions SET is_transfer = 1, transfer_source = 'user' WHERE id = ?", (txn_id,))
            return
        released = transfers.release_partners(conn, [txn_id])
        conn.execute(
            "UPDATE transactions SET is_transfer = 0, transfer_source = 'user', transfer_pair = NULL WHERE id = ?",
            (txn_id,),
        )
        transfers.flag_rows(conn, released)


RULE_DIRECTIONS = ("any", "in", "out")


def add_rule(conn: sqlite3.Connection, pattern: str, category: str, direction: str = "any") -> int:
    """A rule the user asked the app to remember: descriptions containing `pattern` get `category`."""
    if direction not in RULE_DIRECTIONS:
        raise ValueError(f'"{direction}" is not a direction. Use one of: {", ".join(RULE_DIRECTIONS)}.')
    if not pattern.strip():
        raise ValueError("A rule needs some text to match.")
    with conn:
        cur = conn.execute(
            "INSERT INTO rules (match_type, pattern, category, direction) VALUES ('contains', ?, ?, ?)",
            (pattern.strip(), category, direction),
        )
    return cur.lastrowid


def list_rules(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Remembered rules, newest first (a newer rule wins over an older one)."""
    return conn.execute("SELECT * FROM rules ORDER BY id DESC").fetchall()


def delete_rule(conn: sqlite3.Connection, rule_id: int) -> None:
    with conn:
        conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))


def _iso_day(day: date | str) -> str:
    """A date (or datetime), or a YYYY-MM-DD string, as YYYY-MM-DD. Anything else raises ValueError."""
    if isinstance(day, datetime):
        day = day.date()
    if isinstance(day, date):
        return day.isoformat()
    if not re.fullmatch(r"\d{4}-\d\d-\d\d", str(day)):
        raise ValueError(f"{day!r} is not a YYYY-MM-DD date.")
    return date.fromisoformat(str(day)).isoformat()


def set_balance(conn: sqlite3.Connection, account_id: int, as_of: date | str, value_cents: int) -> None:
    """An account's balance (or an investment's value) at the end of one day. A second value for
    the same day replaces the first. Credit cards store what's owed as a negative amount."""
    if isinstance(value_cents, bool) or not isinstance(value_cents, numbers.Integral):
        raise TypeError(f"A balance is whole cents (an int), not {value_cents!r}.")
    day = _iso_day(as_of)
    try:
        with conn:
            conn.execute(
                "INSERT INTO balances (account_id, as_of, value_cents) VALUES (?, ?, ?)"
                " ON CONFLICT(account_id, as_of) DO UPDATE SET value_cents = excluded.value_cents",
                (account_id, day, int(value_cents)),
            )
    except IntegrityError as err:
        raise ValueError(f"No account with id {account_id}.") from err


def list_balances(conn: sqlite3.Connection, account_id: int | None = None) -> list[sqlite3.Row]:
    """Balance snapshots, newest day first: one account's, or everyone's."""
    where, params = ("WHERE account_id = ?", (account_id,)) if account_id is not None else ("", ())
    return conn.execute(
        f"SELECT account_id, as_of, value_cents FROM balances {where} ORDER BY as_of DESC, account_id", params
    ).fetchall()


def delete_balance(conn: sqlite3.Connection, account_id: int, as_of: date | str) -> int:
    with conn:
        cur = conn.execute("DELETE FROM balances WHERE account_id = ? AND as_of = ?", (account_id, _iso_day(as_of)))
    return cur.rowcount


HOLDING_COLUMNS = (
    "account_id", "as_of", "security_key", "symbol", "name", "security_type", "qty", "price", "price_as_of",
    "value_cents", "cost_basis_cents", "source",
)
HOLDING_SOURCES = ("plaid",)


def replace_holdings(conn: sqlite3.Connection, account_id: int, as_of: date | str, source: str,
                     rows: list[dict]) -> int:
    """One account's holdings on one day, from one source: that day's rows from that source are
    deleted, then `rows` (dicts with HOLDING_COLUMNS' keys; account_id, as_of and source are taken
    from the arguments) are inserted. Doesn't commit: the caller's transaction holds it, as
    sync_investments' does. Returns how many were inserted."""
    if source not in HOLDING_SOURCES:
        raise ValueError(f'"{source}" is not a holdings source. Use one of: {", ".join(HOLDING_SOURCES)}.')
    if any(not row.get("security_key") for row in rows):
        raise ValueError("Every holding needs a security_key.")
    day = _iso_day(as_of)
    conn.execute("DELETE FROM holdings WHERE account_id = ? AND as_of = ? AND source = ?", (account_id, day, source))
    conn.executemany(
        f"INSERT INTO holdings ({', '.join(HOLDING_COLUMNS)}) VALUES ({', '.join('?' * len(HOLDING_COLUMNS))})",
        [(account_id, day, row["security_key"], *(row.get(c) for c in HOLDING_COLUMNS[3:11]), source)
         for row in rows],
    )
    return len(rows)


def latest_holdings(conn: sqlite3.Connection, account_ids: list[int] | None = None,
                    previous: bool = False) -> pd.DataFrame:
    """Each account's newest snapshot of holdings (HOLDING_COLUMNS), largest value first: every
    account's, or only `account_ids`' (an empty list gives none). `previous`: instead, each account's
    snapshot from the day before its newest one it has (for the day's change); an account with only
    one day has none. value_cents is int64 (a row without one counts as 0); cost_basis_cents stays
    NA where unknown."""
    where, params = "", ()
    if account_ids is not None:
        if not account_ids:
            return _holdings_frame([])
        where, params = f"AND h.account_id IN ({', '.join('?' * len(account_ids))})", tuple(account_ids)
    newest = "SELECT account_id, MAX(as_of) AS as_of FROM holdings GROUP BY account_id"
    if previous:
        newest = (f"SELECT h2.account_id, MAX(h2.as_of) AS as_of FROM holdings h2 JOIN ({newest}) n"
                  " ON n.account_id = h2.account_id AND h2.as_of < n.as_of GROUP BY h2.account_id")
    rows = conn.execute(
        f"SELECT {', '.join('h.' + c for c in HOLDING_COLUMNS)} FROM holdings h"
        f" JOIN ({newest}) pick ON pick.account_id = h.account_id AND pick.as_of = h.as_of"
        f" WHERE 1 = 1 {where} ORDER BY h.value_cents DESC, h.account_id, h.security_key",
        params,
    ).fetchall()
    return _holdings_frame(rows)


def _holdings_frame(rows) -> pd.DataFrame:
    df = pd.DataFrame([tuple(r) for r in rows], columns=list(HOLDING_COLUMNS))
    df["value_cents"] = df["value_cents"].fillna(0).astype("int64")
    df["cost_basis_cents"] = pd.to_numeric(df["cost_basis_cents"]).astype("Int64")
    return df


def get_meta(conn: sqlite3.Connection, key: str) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else None


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                 (key, value))
