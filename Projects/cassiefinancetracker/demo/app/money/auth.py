"""The login in front of the live app: one username and its scrypt-hashed password in
data/login.json (never the password itself). money/login_ui.py draws the screen.

It's a lock on the page, not encryption: anyone who can open data/ can read the data. A forgotten
password: delete data/login.json, and the next start asks for a new login.

The file: {"version": 1, "users": {"<name as typed>": {"salt", "hash", "n", "r", "p"}}}. It holds
one user for now (set_login replaces the file); the users map leaves room for more later."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
from pathlib import Path

from money import db, plaid_demo

MIN_LENGTH = 8
USERNAME = re.compile(r"[A-Za-z0-9_.-]{3,32}")
N, R, P = 16384, 8, 1
_DUMMY_SALT = bytes(16)  # an unknown username still costs one scrypt, so it answers as slowly


class PasswordFileError(Exception):
    """data/login.json exists but can't be read as version 1."""


def password_path() -> Path:
    return db.DATA_DIR / "login.json"


def required() -> bool:
    """Whether the app asks for the login: in workspace mode, outside the demo, unless MONEY_LOGIN is off
    (tests). With MONEY_DB set (a scratch DB, `money demo`) it doesn't."""
    if os.environ.get("MONEY_LOGIN") == "off" or os.environ.get("MONEY_DB"):
        return False
    return not plaid_demo.running()


def has_login() -> bool:
    return password_path().exists()


def _hash(password: str, salt: bytes, n: int = N, r: int = R, p: int = P) -> bytes:
    return hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=32)


def set_login(username: str, password: str) -> None:
    """Save the login, replacing any earlier one. Raises ValueError for a bad username or a short
    password."""
    name = username.strip()
    if not USERNAME.fullmatch(name):
        raise ValueError("Usernames are 3 to 32 letters, digits, _ . or -.")
    if len(password) < MIN_LENGTH:
        raise ValueError(f"Passwords are at least {MIN_LENGTH} characters.")
    salt = secrets.token_bytes(16)
    data = {"version": 1, "users": {name: {"salt": salt.hex(), "hash": _hash(password, salt).hex(),
                                           "n": N, "r": R, "p": P}}}
    path = password_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _users() -> dict[str, dict]:
    try:
        data = json.loads(password_path().read_text(encoding="utf-8"))
        users = data["users"] if isinstance(data, dict) and data.get("version") == 1 else None
        if not isinstance(users, dict) or not users:
            raise PasswordFileError
        for user in users.values():
            bytes.fromhex(user["salt"]), bytes.fromhex(user["hash"]), int(user["n"]), int(user["r"]), int(user["p"])
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PasswordFileError from error
    return users


def check_file() -> None:
    """Raises PasswordFileError when data/login.json exists but can't be read."""
    _users()


def check_login(username: str, password: str) -> bool:
    """Whether the username (case and outer spaces ignored) and password match the saved login.
    Raises PasswordFileError on a file that can't be read."""
    users = _users()
    key = username.strip().casefold()
    user = next((u for name, u in users.items() if name.casefold() == key), None)
    if user is None:
        _hash(password, _DUMMY_SALT)
        return False
    got = _hash(password, bytes.fromhex(user["salt"]), int(user["n"]), int(user["r"]), int(user["p"]))
    return hmac.compare_digest(got, bytes.fromhex(user["hash"]))
