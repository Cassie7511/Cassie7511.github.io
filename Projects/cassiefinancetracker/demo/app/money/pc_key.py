"""The PC key: 32 random bytes this install keeps in the operating system's credential store
(Windows Credential Manager, protected by the Windows login; the macOS Keychain), through
`keyring`. Each account's data key is also locked with it (money/auth.py's `pc_wrapped`), which is
what lets an emailed reset link keep the account's data: the app unlocks the data key with this
key and locks it again under the new password.

So the data is safe from copies of the files taken off the PC, but not from code run under this
PC's Windows login (README, Accounts). Without the key (another PC, the credential deleted) only
resets stop working: passwords still open their accounts.

Tests never reach the real store: conftest swaps _read and _write for a dict."""

from __future__ import annotations

import hashlib
import os
import secrets

from money import db

SERVICE = "Cassie's FinanceTracker"


def _name() -> str:
    """One key per install: named from its data/ folder's path."""
    return "pc-key-" + hashlib.sha256(str(db.DATA_DIR.resolve()).encode("utf-8")).hexdigest()[:16]


def _read(name: str) -> str | None:
    import keyring

    return keyring.get_password(SERVICE, name)


def _write(name: str, value: str) -> None:
    import keyring

    keyring.set_password(SERVICE, name, value)


def get(create: bool = False) -> bytes | None:
    """The PC key; with `create`, made when there's none. None when the store can't be used."""
    try:
        found = _read(_name())
        if found:
            return bytes.fromhex(found)
        if not create:
            return None
        key = secrets.token_bytes(32)
        _write(_name(), key.hex())
        return key
    except Exception:  # no credential store (a bare Linux box), or one that refused: resets are off
        return None


def lock(data_key: bytes, account_id: str) -> str | None:
    """The account's data key locked with the PC key (AES-GCM, bound to the account id), as hex;
    None without a PC key."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = get(create=True)
    if key is None:
        return None
    nonce = os.urandom(12)
    return (nonce + AESGCM(key).encrypt(nonce, data_key, account_id.encode("ascii"))).hex()


def unlock(locked: str, account_id: str) -> bytes | None:
    """The data key lock() locked; None without the PC key, or when it doesn't open."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key = get()
    if key is None:
        return None
    raw = bytes.fromhex(locked)
    try:
        return AESGCM(key).decrypt(raw[:12], raw[12:], account_id.encode("ascii"))
    except (InvalidTag, ValueError):
        return None
