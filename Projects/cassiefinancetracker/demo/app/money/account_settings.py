"""The signed-in account's own settings, in its encrypted settings.db (money/db.py's settings_path):
its Plaid keys (`plaid_keys`, written like a .env file, so money/plaid_client.py reads and writes
them as it did .env) and its own category rules (`local_rules`, rules.local.yaml's YAML, which
money/rules.py loads in that file's place). Nothing here is ever logged: the keys are secrets."""

from __future__ import annotations

from contextlib import closing

from money import db

PLAID_KEYS = "plaid_keys"
LOCAL_RULES = "local_rules"


def _connect(path=None, key=None):
    """The signed-in account's settings.db, or the one at `path` with `key` (money/auth.py, which
    writes an account's settings before it's signed in)."""
    if path is None:
        path = db.settings_path()
        key = db.key_for(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = db.open_raw(path, key)
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    return conn


def _put(conn, name: str, value: str | None) -> None:
    with conn:
        if value is None:
            conn.execute("DELETE FROM settings WHERE key = ?", (name,))
        else:
            conn.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                         " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (name, value))


def put_for(account_id: str, key: bytes, name: str, value: str | None) -> None:
    """put() for an account that isn't the one signed in (or before anyone is)."""
    with closing(_connect(db.account_dir(account_id) / "settings.db", key)) as conn:
        _put(conn, name, value)


def get_for(account_id: str, key: bytes, name: str) -> str | None:
    path = db.account_dir(account_id) / "settings.db"
    if not path.exists():
        return None
    with closing(_connect(path, key)) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (name,)).fetchone()
    return row[0] if row else None


def active() -> bool:
    """Whether an account is signed in in this run, so its settings take the files' place."""
    return db.current_account() is not None


def get(name: str) -> str | None:
    if not db.settings_path().exists():
        return None
    with closing(_connect()) as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = ?", (name,)).fetchone()
    return row[0] if row else None


def put(name: str, value: str | None) -> None:
    """Store `value` under `name`; None removes it."""
    with closing(_connect()) as conn:
        _put(conn, name, value)
