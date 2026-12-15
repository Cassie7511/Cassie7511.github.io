"""The workspace choice in the app: My real banks (data/money.db, Plaid Production) or Practice
(data/practice.db, Plaid Sandbox's test bank). The databases and their paths are money/db.py's.

- Only in workspace mode (no MONEY_DB). With MONEY_DB set (tests, the demo, a scratch DB) nothing
  here does anything, and the app runs as it always has.
- app.py calls activate() on every run, before anything opens the database: Streamlit runs the
  script in threads of its own, where db's current workspace starts as Real.
- A browser session starts in default() until the Accounts page's switch picks one; the pick is
  kept in the session (CHOICE) and holds on every page.
"""

from __future__ import annotations

from contextlib import closing
from pathlib import Path

import streamlit as st

from money import db, plaid_client, plaid_ui

CHOICE = "workspace_choice"  # session state: the workspace the switch picked; set only by switch()
LABELS = {"real": "My real banks", "practice": "Practice"}
# Session state that holds one workspace's data. switch() drops it, so nothing carries into the
# other workspace: a Transactions "Remember" offer made in Practice would write its rule into the
# real database if pressed there, and a Practice card's Connect with Plaid (CONNECT_FOR, with
# Investment account chosen) would put a real login's account into the real account with that id.
WORKSPACE_STATE = (
    "remember_offers",  # app_pages/2_Transactions.py's OFFERS (a page script: it can't be imported)
    "accounts_flash",  # app_pages/0_Accounts.py's PAGE_FLASH (likewise)
    "portfolio_pick",  # app_pages/1_Overview.py's PICK (likewise): an account id in one workspace
    "plaid-product",  # Connect with Plaid's product radio, which a card's Connect sets
    plaid_ui.CONNECT_FOR,
    plaid_ui.LAUNCH_FLASH,
    plaid_ui.CONNECT_FLASH,
    plaid_ui.DELETED_FLASH,
)


def _has_accounts(path: Path) -> bool:
    """Whether the database at `path` has at least one account. It's opened read-only (with the
    signed-in account's key when it's one of its files), so a missing file is never created; one
    that can't be read counts as none."""
    if not path.is_file():
        return False
    try:
        with closing(db.open_raw(path, db.key_for(path), readonly=True)) as conn:
            return conn.execute("SELECT 1 FROM accounts LIMIT 1").fetchone() is not None
    except db.Error:  # not a database at all, or one without an accounts table
        return False


def default() -> str:
    """The workspace a browser session starts in: Real once its database (data/money.db, or the
    account's) has an account; else
    Practice when a Sandbox key is filled in, so a new user starts on Plaid's test bank; else Real."""
    if _has_accounts(db.workspace_path("real")):
        return "real"
    if plaid_client.key_status().sandbox:
        return "practice"
    return "real"


def activate() -> str | None:
    """Make this run's workspace current: the one the switch picked, else default(). Returns its
    name, or None with MONEY_DB set, when it does nothing."""
    if not db.workspace_mode():
        return None
    name = st.session_state.get(CHOICE) or default()
    db.use_workspace(name)
    return name


def switch() -> None:
    """The Accounts page's My real banks | Practice switch, on the current workspace. It's drawn
    only in workspace mode with a Sandbox key filled in: without one, Practice has no Plaid. A new
    pick is kept in the session, the old workspace's WORKSPACE_STATE is dropped, and the app runs
    again in the new one."""
    if not db.workspace_mode() or not plaid_client.key_status().sandbox:
        return
    current = db.current_workspace()
    picked = st.segmented_control(
        "Workspace",
        ["real", "practice"],
        format_func=LABELS.get,
        key="workspace-switch",
        label_visibility="collapsed",
        default=current,
        required=True,  # clicking the current one leaves it picked, so the switch always shows one
    )
    if picked is not None and picked != current:
        st.session_state[CHOICE] = picked
        for key in WORKSPACE_STATE:
            st.session_state.pop(key, None)
        st.rerun()
