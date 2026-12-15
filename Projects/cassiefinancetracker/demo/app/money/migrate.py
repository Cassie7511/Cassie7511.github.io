"""Moving the 2026-12-13 install into an account, once: its one login (data/login.json), its plain
databases (data/money.db, data/practice.db), its Plaid keys (.env) and its own rules
(rules.local.yaml).

login_ui calls from_legacy when that login signs in and has no account yet. The account gets the
same username and password; each database is copied into an encrypted one (db.encrypt_copy, which
checks every table's row count); the Plaid lines of .env and rules.local.yaml's text go into its
settings. Then the plain databases move into data/plaintext-backup-<day>/ (the account's settings
remember the folder, so only it sees the banner asking to delete it) and data/login.json goes.
.env and rules.local.yaml stay where they are, unread by the app from then on: removing them is the
user's. If anything fails before the move, the new account is undone and nothing else changed."""

from __future__ import annotations

import io
import shutil
from datetime import date
from pathlib import Path

from dotenv import dotenv_values

from money import account_settings, auth, db, plaid_client, rules

BACKUP = "legacy_backup"  # account setting: the backup folder's name under data/
PLAID_NAMES = ("PLAID_CLIENT_ID", "PLAID_SECRET_SANDBOX", "PLAID_SECRET_PRODUCTION", "PLAID_SECRET", "PLAID_ENV")


def plain_files() -> dict[str, Path]:
    return {"real": db.REAL_DB_PATH, "practice": db.DATA_DIR / "practice.db"}


def _plaid_lines(path: Path) -> str:
    """The .env file's Plaid lines only, written as the keys form writes them."""
    if not path.exists():
        return ""
    values = dotenv_values(path, encoding="utf-8")
    keys = {name: (values.get(name) or "").strip() for name in PLAID_NAMES}
    return plaid_client._with_keys("", {name: value for name, value in keys.items() if value})


def from_legacy(username: str, password: str, today: date | None = None) -> auth.Account:
    """Make the login's account and move the install's data into it (above). The caller has checked
    the password against data/login.json. Raises what failed, with the account undone."""
    name = auth.legacy_name(username)
    account = auth.create_account(name, password, migrating=True)
    folder = db.account_dir(account.id)
    before = db.current_account()
    try:
        for workspace, plain in plain_files().items():
            if plain.exists():
                db.encrypt_copy(plain, folder / db.WORKSPACE_FILES[workspace], account.key)
        db.use_account(account.id, account.key)
        keys = _plaid_lines(plaid_client.env_file())
        if keys:
            account_settings.put(account_settings.PLAID_KEYS, keys)
        local = rules.local_rules_path()
        if local.exists():
            account_settings.put(account_settings.LOCAL_RULES, local.read_text(encoding="utf-8"))
        backup = db.DATA_DIR / f"plaintext-backup-{(today or date.today()).isoformat()}"
        account_settings.put(BACKUP, backup.name)
    except BaseException:
        shutil.rmtree(folder, ignore_errors=True)
        auth.remove_account(name)
        raise
    finally:
        if before is None:  # the sign-in screen's run: login_ui signs the account in itself
            db.use_account(None)
    backup.mkdir(parents=True, exist_ok=True)
    for plain in plain_files().values():
        for part in (plain, plain.with_name(plain.name + "-journal"), plain.with_name(plain.name + "-wal"),
                     plain.with_name(plain.name + "-shm")):
            if part.exists():
                shutil.move(str(part), str(backup / part.name))
    auth.legacy_path().unlink(missing_ok=True)
    return account


def backup_left() -> str | None:
    """The signed-in account's backup folder from from_legacy, while it's still there."""
    if not account_settings.active():
        return None
    name = account_settings.get(BACKUP)
    return name if name and (db.DATA_DIR / name).exists() else None
