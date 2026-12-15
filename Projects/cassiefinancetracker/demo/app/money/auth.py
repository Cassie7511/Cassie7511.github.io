"""The accounts in front of the live app: data/accounts.json lists them, each with its own folder of
encrypted databases under data/accounts/<id>/ (money/db.py opens them). money/login_ui.py draws the
screens.

Each account has a random 32-byte data key, which encrypts its databases (SQLCipher). The key is
never stored as it is: one scrypt of the password gives 64 bytes, the first half kept as the
password's check (`hash`), the second half XORed with the data key (`wrapped`). So only the
password opens the data, and changing it rewrites one entry here, not the databases. Deleting this
file opens nothing: a new account gets a new folder and a new key. A forgotten password loses that
account's data.

The file: {"version": 2, "users": {"<name as typed>": {"id", "salt", "hash", "wrapped", "n", "r", "p"}}}.

data/login.json, the one-user login of 2026-12-13 (version 1: a password check and no data key), is
only read to move its user into an account (money/migrate.py)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
from dataclasses import dataclass
from pathlib import Path

from money import db, plaid_demo

MIN_LENGTH = 8
USERNAME = re.compile(r"[A-Za-z0-9_.-]{3,32}")
N, R, P = 16384, 8, 1
KEY_BYTES = 32
_DUMMY_SALT = bytes(16)  # an unknown username still costs one scrypt, so it answers as slowly
# Held around every read, change and save of the registry, so two accounts made (or a password
# changed) at once can't overwrite each other. Every writer is in the app's one process: the tools
# only read it.
_REGISTRY_LOCK = threading.RLock()


class RegistryError(Exception):
    """data/accounts.json exists but can't be read as version 2."""


@dataclass(frozen=True)
class Account:
    id: str  # its folder's name under data/accounts/
    name: str  # as first typed
    key: bytes  # the data key: in memory only, never written down


def registry_path() -> Path:
    return db.DATA_DIR / "accounts.json"


def legacy_path() -> Path:
    return db.DATA_DIR / "login.json"


def required() -> bool:
    """Whether the app asks for the login: in workspace mode, outside the demo, unless MONEY_LOGIN is off
    (tests). With MONEY_DB set (a scratch DB, `money demo`) it doesn't."""
    if os.environ.get("MONEY_LOGIN") == "off" or os.environ.get("MONEY_DB"):
        return False
    return not plaid_demo.running()


def _derive(password: str, salt: bytes, n: int = N, r: int = R, p: int = P) -> tuple[bytes, bytes]:
    """The password's check and the key that unwraps the data key."""
    out = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=64, maxmem=64 * 1024 * 1024)
    return out[:32], out[32:]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def _check_password(password: str) -> None:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"Passwords are at least {MIN_LENGTH} characters.")


def _entry(account_id: str, password: str, key: bytes) -> dict:
    salt = secrets.token_bytes(16)
    check, wrap = _derive(password, salt)
    return {"id": account_id, "salt": salt.hex(), "hash": check.hex(), "wrapped": _xor(key, wrap).hex(),
            "n": N, "r": R, "p": P}


def _users() -> dict[str, dict]:
    """The registry's users; {} with no file. Raises RegistryError on one that can't be read."""
    path = registry_path()
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        users = data["users"] if isinstance(data, dict) and data.get("version") == 2 else None
        if not isinstance(users, dict):
            raise RegistryError
        for user in users.values():
            if not re.fullmatch(r"[0-9a-f]{16}", user["id"]):
                raise RegistryError
            bytes.fromhex(user["salt"]), bytes.fromhex(user["hash"]), bytes.fromhex(user["wrapped"])
            int(user["n"]), int(user["r"]), int(user["p"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RegistryError from error
    return users


def _save(users: dict[str, dict]) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps({"version": 2, "users": users}, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _find(users: dict[str, dict], username: str) -> tuple[str, dict] | tuple[None, None]:
    key = username.strip().casefold()
    return next(((name, u) for name, u in users.items() if name.casefold() == key), (None, None))


def has_accounts() -> bool:
    """Whether there's at least one account. Raises RegistryError on a file that can't be read."""
    return bool(_users())


def check_file() -> None:
    """Raises RegistryError when data/accounts.json exists but can't be read."""
    _users()


def _legacy_users() -> dict[str, dict]:
    try:
        data = json.loads(legacy_path().read_text(encoding="utf-8"))
        users = data["users"] if data.get("version") == 1 else {}
        return users if isinstance(users, dict) else {}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return {}


def create_account(username: str, password: str, key: bytes | None = None, *, migrating: bool = False) -> Account:
    """Add an account with a new folder id and data key (or `key`, when moving an old login in).
    Raises ValueError for a bad or taken username or a short password. While data/login.json is
    there, its username is taken too, kept for its own move (money/migrate.py passes `migrating`)."""
    name = username.strip()
    if not USERNAME.fullmatch(name):
        raise ValueError("Usernames are 3 to 32 letters, digits, _ . or -.")
    _check_password(password)
    with _REGISTRY_LOCK:
        return _create(name, password, key, migrating)


def _create(name: str, password: str, key: bytes | None, migrating: bool) -> Account:
    users = _users()
    if _find(users, name)[0] is not None or (not migrating and _find(_legacy_users(), name)[0] is not None):
        raise ValueError("That username is taken.")
    ids = {u["id"] for u in users.values()}
    account_id = secrets.token_hex(8)
    while account_id in ids:
        account_id = secrets.token_hex(8)
    key = key or secrets.token_bytes(KEY_BYTES)
    users[name] = _entry(account_id, password, key)
    _save(users)
    return Account(account_id, name, key)


def _unlock(name: str, user: dict, password: str) -> Account | None:
    check, wrap = _derive(password, bytes.fromhex(user["salt"]), int(user["n"]), int(user["r"]), int(user["p"]))
    if not hmac.compare_digest(check, bytes.fromhex(user["hash"])):
        return None
    return Account(user["id"], name, _xor(bytes.fromhex(user["wrapped"]), wrap))


def sign_in(username: str, password: str) -> Account | None:
    """The account, its data key unwrapped, when the username (case and outer spaces ignored) and
    password match; else None. Raises RegistryError on a file that can't be read."""
    name, user = _find(_users(), username)
    if user is None:
        _derive(password, _DUMMY_SALT)
        return None
    return _unlock(name, user, password)


def change_password(username: str, old: str, new: str) -> Account:
    """A new password for the account; its data key, and so its databases, stay as they are.
    Raises ValueError for a wrong current password or a short new one."""
    _check_password(new)
    with _REGISTRY_LOCK:
        users = _users()
        name, user = _find(users, username)
        account = _unlock(name, user, old) if user else None
        if account is None:
            raise ValueError("The current password is wrong.")
        users[name] = _entry(account.id, new, account.key)
        _save(users)
    return account


# The 2026-12-13 login (data/login.json, version 1).
def has_legacy() -> bool:
    return legacy_path().exists()


def _legacy_hash(password: str, salt: bytes, n: int = N, r: int = R, p: int = P) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)


def check_legacy(username: str, password: str) -> bool:
    """Whether the username and password match data/login.json's login. False on a file that can't
    be read."""
    try:
        _, user = _find(_legacy_users(), username)
        if user is None:
            _legacy_hash(password, _DUMMY_SALT)
            return False
        got = _legacy_hash(password, bytes.fromhex(user["salt"]), int(user["n"]), int(user["r"]), int(user["p"]))
        return hmac.compare_digest(got, bytes.fromhex(user["hash"]))
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return False


def legacy_name(username: str) -> str:
    """data/login.json's username as it was first typed, for the username typed now."""
    data = json.loads(legacy_path().read_text(encoding="utf-8"))
    name, _ = _find(data["users"], username)
    if name is None:
        raise ValueError("No such login.")
    return name


def remove_account(username: str) -> None:
    """Take the account out of the registry (its folder stays: money/migrate.py removes the one it
    made when moving in fails)."""
    with _REGISTRY_LOCK:
        users = _users()
        name, _ = _find(users, username)
        if name is not None:
            del users[name]
            _save(users)


def sign_in_for_tool(username: str | None, ask_password) -> str | None:
    """For the command-line tools (tools/start_tracking.py, remove_csv_rows.py): sign in so the
    tool opens the account's encrypted database (db.use_account). `username` is --user's value; with
    none, the install's one account. `ask_password(prompt)` reads the password (getpass.getpass).
    Returns an error to print, or None when the tool may go on. With MONEY_DB set, or no accounts yet
    (an install from before accounts), nothing is needed: the plain database, as before."""
    if os.environ.get("MONEY_DB") or not has_accounts():
        return None
    users = _users()
    if username is None:
        if len(users) != 1:
            return "This install has more than one account: name yours with --user."
        username = next(iter(users))
    account = sign_in(username, ask_password(f"Password for {username.strip()}: "))
    if account is None:
        return "Wrong username or password."
    db.use_account(account.id, account.key)
    return None
