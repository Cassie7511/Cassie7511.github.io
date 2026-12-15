"""The accounts in front of the live app, one per email: data/accounts.json lists them, each with its
own folder of encrypted databases under data/accounts/<id>/ (money/db.py opens them).
money/login_ui.py draws the screens.

Each account has a random 32-byte data key, which encrypts its databases (SQLCipher). It's stored
locked two ways, never as it is:
- by the password: one scrypt of the password gives 64 bytes, the first half kept as the password's
  check (`hash`), the second XORed with the data key (`wrapped`);
- by the PC key (money/pc_key.py, in the OS credential store): `pc_wrapped`. That's what lets an
  emailed reset link keep the data: request_reset, then use_reset.

Emails aren't readable in the file. An account is found by `lookup`, SHA-256 of the install's salt
and the email; the email itself is sealed to the admin's public key (`email_sealed`,
money/sealing.py), so only the admin, signed in, can list who has accounts (admin_list). The admin
is the first account made on the install; its private key lives in its own encrypted settings.db.

The file, version 3: {"version": 3, "salt", "admin": {"public_key", "lookup"} | null,
"users": {lookup: {"id", "salt", "hash", "wrapped", "n", "r", "p", "pc_wrapped", "email_sealed",
"created", "reset"?: {"token_hash", "expires"}}}, "legacy": {username: {...}}}. `legacy` holds the
username accounts of version 2 (2026-12-15), each until it signs in once with its username and adds
its email (add_email)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path

from money import account_settings, db, pc_key, plaid_demo, sealing

MIN_LENGTH = 8
EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
MAX_EMAIL = 254
N, R, P = 16384, 8, 1
KEY_BYTES = 32
RESET_MINUTES = 30
ADMIN_PRIVATE_KEY = "admin_private_key"  # account setting: the admin's X25519 private key, hex
OWN_EMAIL = "email"  # account setting: the account's own email (the registry only has it sealed)
_DUMMY_SALT = bytes(16)  # an unknown email still costs one scrypt, so it answers as slowly
# Held around every read, change and save of the registry, so two accounts made (or a password
# changed) at once can't overwrite each other. Every writer is in the app's one process: the tools
# only read it.
_REGISTRY_LOCK = threading.RLock()

EXPIRED = "This link has expired. Ask for a new one."
NO_PC_KEY = "Resetting a password isn't available on this PC."
WAIT_FOR_ADMIN = ("New accounts open once an existing account has signed in with its username and "
                  "added its email.")


class RegistryError(Exception):
    """data/accounts.json exists but can't be read."""


@dataclass(frozen=True)
class Account:
    id: str  # its folder's name under data/accounts/
    name: str  # its email; a version 2 account's username until it adds one
    key: bytes  # the data key: in memory only, never written down
    needs_email: bool = False  # a version 2 username account: asked for its email once
    admin: bool = False


def registry_path() -> Path:
    return db.DATA_DIR / "accounts.json"


def required() -> bool:
    """Whether the app asks for the login: in workspace mode, outside the demo, unless MONEY_LOGIN is off
    (tests). With MONEY_DB set (a scratch DB, `money demo`) it doesn't."""
    if os.environ.get("MONEY_LOGIN") == "off" or os.environ.get("MONEY_DB"):
        return False
    return not plaid_demo.running()


def normalize_email(email: str) -> str:
    """The email as accounts are found by it: without outer spaces, in lower case. Raises ValueError
    when it doesn't look like an email."""
    email = email.strip().lower()
    if len(email) > MAX_EMAIL or not EMAIL.fullmatch(email):
        raise ValueError("Enter a valid email.")
    return email


def _derive(password: str, salt: bytes, n: int = N, r: int = R, p: int = P) -> tuple[bytes, bytes]:
    """The password's check and the key that unwraps the data key."""
    out = hashlib.scrypt(password.encode("utf-8"), salt=salt, n=n, r=r, p=p, dklen=64, maxmem=64 * 1024 * 1024)
    return out[:32], out[32:]


def _xor(a: bytes, b: bytes) -> bytes:
    return bytes(x ^ y for x, y in zip(a, b, strict=True))


def _check_password(password: str) -> None:
    if len(password) < MIN_LENGTH:
        raise ValueError(f"Passwords are at least {MIN_LENGTH} characters.")


def _password_fields(password: str, key: bytes) -> dict:
    salt = secrets.token_bytes(16)
    check, wrap = _derive(password, salt)
    return {"salt": salt.hex(), "hash": check.hex(), "wrapped": _xor(key, wrap).hex(), "n": N, "r": R, "p": P}


def _check_entry(user: dict) -> None:
    if not re.fullmatch(r"[0-9a-f]{16}", user["id"]):
        raise ValueError
    bytes.fromhex(user["salt"]), bytes.fromhex(user["hash"]), bytes.fromhex(user["wrapped"])
    int(user["n"]), int(user["r"]), int(user["p"])


def _empty() -> dict:
    return {"version": 3, "salt": secrets.token_bytes(16).hex(), "admin": None, "users": {}, "legacy": {}}


def _load() -> dict:
    """The registry; a new empty one with no file. A version 2 file reads as version 3 with its
    accounts under `legacy`. Raises RegistryError on a file that can't be read."""
    path = registry_path()
    if not path.exists():
        return _empty()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError
        if data.get("version") == 2:
            users = data["users"]
            if not isinstance(users, dict):
                raise ValueError
            data = _empty() | {"legacy": users}
        elif data.get("version") != 3:
            raise ValueError
        bytes.fromhex(data["salt"])
        if not isinstance(data["users"], dict) or not isinstance(data.get("legacy", {}), dict):
            raise ValueError
        data.setdefault("legacy", {})
        for user in [*data["users"].values(), *data["legacy"].values()]:
            _check_entry(user)
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise RegistryError from error
    return data


def _save(data: dict) -> None:
    path = registry_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def _lookup(data: dict, email: str) -> str:
    return hashlib.sha256(bytes.fromhex(data["salt"]) + email.encode("utf-8")).hexdigest()


def _legacy_find(data: dict, username: str) -> tuple[str, dict] | tuple[None, None]:
    key = username.strip().casefold()
    return next(((name, u) for name, u in data["legacy"].items() if name.casefold() == key), (None, None))


def has_accounts() -> bool:
    """Whether there's at least one account. Raises RegistryError on a file that can't be read."""
    data = _load()
    return bool(data["users"] or data["legacy"])


def check_file() -> None:
    """Raises RegistryError when data/accounts.json exists but can't be read."""
    _load()


def _new_id(data: dict) -> str:
    ids = {u["id"] for u in [*data["users"].values(), *data["legacy"].values()]}
    account_id = secrets.token_hex(8)
    while account_id in ids:
        account_id = secrets.token_hex(8)
    return account_id


def _store_private_key(account_id: str, key: bytes, private: bytes) -> None:
    account_settings.put_for(account_id, key, ADMIN_PRIVATE_KEY, private.hex())


def _v3_entry(data: dict, account_id: str, email: str, key: bytes, password_fields: dict) -> tuple[dict, bool]:
    """A version 3 entry for `email`, making this account the admin when there's none yet.
    Returns the entry and whether it's the admin's."""
    made_admin = False
    if data["admin"] is None:
        private, public = sealing.keypair()
        _store_private_key(account_id, key, private)
        data["admin"] = {"public_key": public.hex(), "lookup": _lookup(data, email)}
        made_admin = True
    account_settings.put_for(account_id, key, OWN_EMAIL, email)
    entry = {"id": account_id, **password_fields,
             "pc_wrapped": pc_key.lock(key, account_id),
             "email_sealed": sealing.seal(bytes.fromhex(data["admin"]["public_key"]), email.encode("utf-8")),
             "created": date.today().isoformat()}
    return entry, made_admin


def _is_admin(data: dict, lookup: str) -> bool:
    return bool(data["admin"]) and data["admin"]["lookup"] == lookup


def create_account(email: str, password: str) -> Account:
    """Add an account for `email` with a new folder id and data key. The first one on an empty
    install is the admin. Raises ValueError for a bad or taken email, a short password, or an
    install whose username accounts haven't moved to emails yet (WAIT_FOR_ADMIN)."""
    email = normalize_email(email)
    _check_password(password)
    with _REGISTRY_LOCK:
        data = _load()
        if data["admin"] is None and (data["users"] or data["legacy"]):
            # Username accounts from before emails, none moved yet: the first of them to add its
            # email becomes the admin, never someone signing up at the screen meanwhile.
            raise ValueError(WAIT_FOR_ADMIN)
        lookup = _lookup(data, email)
        if lookup in data["users"]:
            raise ValueError("That email already has an account.")
        account_id = _new_id(data)
        key = secrets.token_bytes(KEY_BYTES)
        entry, _ = _v3_entry(data, account_id, email, key, _password_fields(password, key))
        data["users"][lookup] = entry
        _save(data)
        return Account(account_id, email, key, admin=_is_admin(data, lookup))


def _unlock(user: dict, password: str) -> bytes | None:
    check, wrap = _derive(password, bytes.fromhex(user["salt"]), int(user["n"]), int(user["r"]), int(user["p"]))
    if not hmac.compare_digest(check, bytes.fromhex(user["hash"])):
        return None
    return _xor(bytes.fromhex(user["wrapped"]), wrap)


def sign_in(login: str, password: str) -> Account | None:
    """The account, its data key unwrapped, when the email (case and outer spaces ignored) and
    password match; else None. A version 2 account signs in with its username, once
    (needs_email). Raises RegistryError on a file that can't be read."""
    data = _load()
    if "@" in login:
        try:
            email = normalize_email(login)
        except ValueError:
            email = None
        lookup = _lookup(data, email) if email else None
        user = data["users"].get(lookup) if lookup else None
        if user is None:
            _derive(password, _DUMMY_SALT)
            return None
        key = _unlock(user, password)
        return Account(user["id"], email, key, admin=_is_admin(data, lookup)) if key else None
    name, user = _legacy_find(data, login)
    if user is None:
        _derive(password, _DUMMY_SALT)
        return None
    key = _unlock(user, password)
    return Account(user["id"], name, key, needs_email=True) if key else None


def add_email(account: Account, email: str) -> Account:
    """Move a version 2 username account to `email` (its password stays). The first account to get
    an email on an install without an admin becomes it. Raises ValueError for a bad or taken email."""
    email = normalize_email(email)
    with _REGISTRY_LOCK:
        data = _load()
        name, user = _legacy_find(data, account.name)
        if user is None or user["id"] != account.id:
            raise ValueError("That account has an email already.")
        lookup = _lookup(data, email)
        if lookup in data["users"]:
            raise ValueError("That email already has an account.")
        fields = {k: user[k] for k in ("salt", "hash", "wrapped", "n", "r", "p")}
        entry, _ = _v3_entry(data, account.id, email, account.key, fields)
        data["users"][lookup] = entry
        del data["legacy"][name]
        _save(data)
        return Account(account.id, email, account.key, admin=_is_admin(data, lookup))


def change_password(account: Account, old: str, new: str) -> Account:
    """A new password for the account; its data key, and so its databases, stay as they are. A
    pending reset link stops working. Raises ValueError for a wrong current password or a short new one."""
    _check_password(new)
    with _REGISTRY_LOCK:
        data = _load()
        if account.needs_email:
            _, user = _legacy_find(data, account.name)
        else:
            user = data["users"].get(_lookup(data, account.name))
        if user is None or user["id"] != account.id or _unlock(user, old) != account.key:
            raise ValueError("The current password is wrong.")
        user.update(_password_fields(new, account.key))
        user.pop("reset", None)  # a link sent before the change no longer works
        _save(data)
    return account


# Forgot password? (login_ui): request_reset makes a token the caller emails as a link; use_reset
# takes it back with a new password.
def resets_available() -> bool:
    """Whether this PC holds its key (money/pc_key.py), which a reset needs to keep the data."""
    return pc_key.get() is not None


def request_reset(email: str, now: datetime | None = None) -> str | None:
    """A new reset token for the account with `email`, valid RESET_MINUTES and replacing any earlier
    one; None when there's no such account or it can't be reset on this PC. The caller says the same
    either way, so the screen never tells whether an email has an account."""
    try:
        email = normalize_email(email)
    except ValueError:
        return None
    with _REGISTRY_LOCK:
        data = _load()
        user = data["users"].get(_lookup(data, email))
        if user is None or not user.get("pc_wrapped") or not resets_available():
            return None
        token = secrets.token_urlsafe(32)
        expires = (now or datetime.now()) + timedelta(minutes=RESET_MINUTES)
        user["reset"] = {"token_hash": hashlib.sha256(token.encode("ascii")).hexdigest(),
                         "expires": expires.isoformat(timespec="seconds")}
        _save(data)
    return token


def use_reset(token: str, new_password: str, now: datetime | None = None) -> Account:
    """Set a new password with a reset token: the data key comes back through the PC key and is
    wrapped under the new password, so every row stays. The token works once. Raises ValueError
    for a short password, an unknown, used or expired token (EXPIRED), or no PC key (NO_PC_KEY)."""
    _check_password(new_password)
    digest = hashlib.sha256(token.encode("ascii", "replace")).hexdigest()
    with _REGISTRY_LOCK:
        data = _load()
        found = next(((lookup, u) for lookup, u in data["users"].items()
                      if u.get("reset") and hmac.compare_digest(u["reset"]["token_hash"], digest)), None)
        if found is None:
            raise ValueError(EXPIRED)
        lookup, user = found
        if datetime.fromisoformat(user["reset"]["expires"]) < (now or datetime.now()):
            del user["reset"]
            _save(data)
            raise ValueError(EXPIRED)
        key = pc_key.unlock(user["pc_wrapped"], user["id"])
        if key is None:
            raise ValueError(NO_PC_KEY)
        user.update(_password_fields(new_password, key))
        del user["reset"]
        _save(data)
        email = _email_for(data, lookup, key)
        return Account(user["id"], email, key, admin=_is_admin(data, lookup))


def _email_for(data: dict, lookup: str, key: bytes) -> str:
    """An account's own email, from its own settings (the registry only has it sealed to the admin)."""
    return account_settings.get_for(data["users"][lookup]["id"], key, OWN_EMAIL) or "your account"


@dataclass(frozen=True)
class Listed:
    id: str
    email: str
    created: str
    reset_pending: bool
    admin: bool


def admin_list(account: Account) -> list[Listed]:
    """Every account's email, for the admin only (ValueError for anyone else). Version 2 accounts
    that haven't added an email yet are listed by username."""
    data = _load()
    if not account.admin or data["admin"] is None:
        raise ValueError("Only this PC's admin can see the accounts.")
    private = bytes.fromhex(account_settings.get_for(account.id, account.key, ADMIN_PRIVATE_KEY))
    listed = [Listed(u["id"], sealing.unseal(private, u["email_sealed"]).decode("utf-8"), u.get("created", ""),
                     "reset" in u, _is_admin(data, lookup))
              for lookup, u in data["users"].items()]
    listed += [Listed(u["id"], f"{name} (no email yet)", "", False, False) for name, u in data["legacy"].items()]
    return sorted(listed, key=lambda a: (not a.admin, a.email))


def admin_delete(account: Account, account_id: str) -> None:
    """The admin deletes another account: its entry and its folder. Its Plaid connections stay at
    Plaid (only its own keys could remove them). Raises ValueError for anyone but the admin, or
    for the admin's own account."""
    with _REGISTRY_LOCK:
        data = _load()
        if not account.admin or data["admin"] is None:
            raise ValueError("Only this PC's admin can delete accounts.")
        if account_id == account.id:
            raise ValueError("The admin's own account can't be deleted here.")
        for group in (data["users"], data["legacy"]):
            for name, user in list(group.items()):
                if user["id"] == account_id:
                    del group[name]
        _save(data)
    shutil.rmtree(db.account_dir(account_id), ignore_errors=True)


def sign_in_for_tool(email: str | None, ask_password) -> str | None:
    """For the command-line tools (tools/start_tracking.py, remove_csv_rows.py): sign in so the
    tool opens the account's encrypted database (db.use_account). `email` is --email's value (needed:
    the registry can't say which emails it holds). `ask_password(prompt)` reads the password
    (getpass.getpass). Returns an error to print, or None when the tool may go on. With MONEY_DB set,
    or no accounts yet, nothing is needed: the plain database, as before."""
    if os.environ.get("MONEY_DB") or not has_accounts():
        return None
    if email is None:
        return "Name your account with --email."
    account = sign_in(email, ask_password(f"Password for {email.strip()}: "))
    if account is None:
        return "Wrong email or password."
    db.use_account(account.id, account.key)
    return None
