"""What's left of moving the 2026-12-13 install into an account (done on the user's PC 2026-12-15,
and its code removed 2026-12-15 once it had run): the banner asking to delete the plaintext backup
folder it left, for the account that made it (its settings remember the folder's name)."""

from __future__ import annotations

from money import account_settings, db

BACKUP = "legacy_backup"  # account setting: the backup folder's name under data/


def backup_left() -> str | None:
    """The signed-in account's backup folder from from_legacy, while it's still there."""
    if not account_settings.active():
        return None
    name = account_settings.get(BACKUP)
    return name if name and (db.DATA_DIR / name).exists() else None
