"""The Accounts page's Plaid parts: Sync now; Connect with Plaid (Start, the link to Plaid's login
page, I've finished logging in, Cancel, then matching the new connection's accounts); and on a
linked card, its last sync and, when its bank wants a new login, Reconnect. Also the sync app.py
runs once per browser session and workspace when the app opens (launch_sync), above whichever page
opens.

The flow itself lives in money/plaid_link.py and money/plaid_sync.py; this module draws it. Plaid
comes from `plaid_client.client()`, looked up on the module every run, so the tests' fake_plaid
fixture stands in for it.

- One link at a time (plaid_link): while one is pending there's no Start and no Reconnect, only the
  link to its login page, I've finished logging in, and Cancel. A new connection's buttons sit in
  Connect with Plaid; a reconnection's on the cards of the accounts that login feeds (or in Connect
  with Plaid when none does).
- In Real (Production) Start waits for a tick (SLOT_TICK): each bank login uses one of the Plaid
  plan's Items for good. Practice's made-up banks and Reconnect use none, so they have no tick. In
  Sandbox (in_sandbox), which has no limit on connections, the page says nothing of slots at all.
- Connecting finishes by itself (login_flow): those buttons sit in a fragment that asks Plaid
  every POLL_SECONDS whether the login is done, for POLL_FOR after Start (polling), and finishes
  the link as the button does. It asks quietly: nothing is said while Plaid isn't done, and a
  transient error waits (backoff) before the next ask. Any other error stops the asking for that
  link and says why. The button still works.
- The login page's address is kept in the browser session, not with the pending link: after a
  refresh or a restart the page can still finish the link, but the link to Plaid's page is gone,
  and the page says so.
- When Plaid can't send a new connection's accounts, the failure is remembered for the browser
  session: Try again asks again, and when the bank wants a new login, Reconnect is offered there.
- Plaid's keys are pasted into Connect with Plaid (keys_form), which writes them into the signed-in account's settings (else .env); Plaid is
  set up on the rerun. Without keys Connect with Plaid is open and asks for them; in Real with no
  Production secret it asks for that one. Once Plaid works, Change Plaid keys sits at the end, and
  opens, Connect with Plaid with it, when Plaid answers INVALID_API_KEYS; what's said then (here and
  in a sync's notes) says to paste the keys again there. No key is ever shown back.
- A hand-added investment account's card (Edward Jones, its values typed) has Connect with Plaid
  (card_connect) while Start could be pressed: it opens Connect with Plaid with Investment
  account chosen, and the matching form then puts the connection's one investment account into
  that account (CONNECT_FOR), so its typed values stay. In Real, Start still waits for the tick.
- Sandbox keys on the real data/money.db (sandbox_on_real_data): no Start, Reconnect, matching,
  Sync now or Disconnect and delete, and no launch sync; Connect with Plaid says why.
- The demo's stand-in for Plaid (env "demo", money/plaid_demo.py): Connect with Plaid says
  connecting is off (DEMO_NOTE) instead of Start or a matching form; Sync now and the launch sync
  run as usual.
- No access token reaches the page: it shows institutions, account names and masks, and Plaid's
  error codes, never an error's text.
- Disconnect and delete (disconnect_section), at the bottom of the page and never in the demo or
  under the sandbox lock, removes every connection in the workspace at Plaid. Its tick is the
  workspace's own (delete_confirm_key). Only once they're all gone is the workspace's
  database file deleted, on the next run, before the page opens it again (finish_delete).
"""

from __future__ import annotations

import html
import random
import re
import sqlite3
from collections import Counter
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import streamlit as st

from money import account_settings, db, plaid_client, plaid_demo, plaid_link, plaid_sync, theme
from money.plaid_client import Plaid, PlaidError
from money.plaid_sync import Item, Link
from money.totals import fmt_day

PRODUCTS = {"transactions": "Bank or credit card", "investments": "Investment account"}
CONNECT_FLASH = "plaid_connect_flash"  # notes shown at the top of Connect with Plaid
CONNECT_FOR = "plaid_connect_for"  # session state: the app account id a card's Connect with Plaid was pressed for
CONNECTING = ("Connecting {name}: press Start, then log in at Plaid. Its investment account goes into {name}, "
              "keeping the values you typed.")
CONNECT_TOAST = "Connect with Plaid is open at the top of this page."  # a card's Connect, said by the card
LOGIN_PAGE = "plaid_login_page"  # session state: {"link_token", "url"} of the link started in this session
SKIP = "skip"  # a matching choice: don't track (save_links' None)
CHOICE_LABELS = {plaid_link.NEW: "Add as a new account", SKIP: "Don't track"}

SETUP_INTRO = "Add your Plaid keys to connect banks. They're saved in the .env file in this folder, on this PC only."
ACCOUNT_SETUP_INTRO = "Add your Plaid keys to connect banks. They're saved in your account, encrypted, on this PC only."


def setup_intro() -> str:
    """Signed in to an account, the keys go into its settings (money/account_settings.py), else .env."""
    return ACCOUNT_SETUP_INTRO if account_settings.active() else SETUP_INTRO
HOW_TO_KEYS = (
    "Sign up free at https://dashboard.plaid.com, then Developers → Keys. Your Sandbox secret works straight away, "
    "for Practice.\n\n"
    "Real banks need Plaid to approve your account for Production; the free Trial plan covers 10 bank logins, and "
    "some banks (OAuth ones such as Chase or Wells Fargo) also need the company profile and security questionnaire "
    "done in Plaid's dashboard.\n\n"
    "Or with Plaid's command-line tool: `plaid keys write --env sandbox --gitignore`, run in this folder."
)
REAL_NEEDS_PRODUCTION = ("Real banks need your Plaid Production secret. Add it below, or try Practice with Plaid's "
                         "test bank.")
MISSING_KEYS = "Paste your client ID and at least one secret."
NO_KEY_TYPED = "Paste at least one key."
SAVED_KEYS = "Saved your Plaid keys."
KEY_FIELDS = ("plaid-key-client-id", "plaid-key-sandbox", "plaid-key-production")  # the keys form's widget keys
KEYS_FLASH = "plaid_keys_flash"  # what's wrong with what the keys form was given, under it
KEYS_REJECTED = "plaid_keys_rejected"  # session state: Plaid refused the keys (opens Change Plaid keys)
INVALID_API_KEYS = plaid_sync.INVALID_API_KEYS  # Plaid's error code for keys it doesn't take
# What to do when Plaid refuses the keys, wherever this page says it (a sync says it in plaid_sync).
KEYS_REFUSED = f"Plaid didn't accept your keys ({INVALID_API_KEYS}). Paste them again under Change Plaid keys."
FINISH_KEYS_REFUSED = (f"Plaid didn't accept your keys ({INVALID_API_KEYS}). Paste them again under Change Plaid "
                       "keys, then press I've finished logging in.")
DELETE_KEYS_REFUSED = "Plaid didn't accept your keys: paste them again under Change Plaid keys."
NOT_YET = "Plaid hasn't finished yet. Finish logging in on Plaid's page, then press this again."
CANCEL_NOTE = ("Cancel only if you didn't finish logging in at Plaid. A finished login already counts toward "
               "Plaid's 10 connections, and cancelling gives it up.")
# A new connection: Plaid keeps a finished login's public token for 30 minutes, and after that the
# Item still uses one of the plan's 10 slots but can never be exchanged.
NEW_TAB = ("Plaid's page opens in a new tab. Log in there, then come back to this tab: it notices when you're done. "
           "Plaid keeps a finished login for only 30 minutes; after that it can't be finished here and still uses "
           "one of your 10 connections.")
EARLIER_VISIT = ("The link to Plaid's page was made in an earlier visit to this page. If you've logged in there, "
                 "press I've finished logging in straight away: Plaid keeps a finished login for only 30 minutes, "
                 "and after that it can't be finished here and still uses one of your 10 connections. "
                 "If not, cancel and start again.")
# A reconnection makes no new Item and has no public token, so neither the window nor a slot applies.
RECONNECT_NEW_TAB = ("Plaid's page opens in a new tab. Log in there, then come back to this tab: it notices when "
                     "you're done.")
RECONNECT_EARLIER_VISIT = ("The link to Plaid's page was made in an earlier visit to this page. "
                           "If you've logged in there, press I've finished logging in. If not, cancel and start again.")
# A new connection in Sandbox (in_sandbox): the same 30 minutes, but Sandbox has no limit on
# connections, so no slot is lost.
PRACTICE_NEW_TAB = ("Plaid's page opens in a new tab. Log in there, then come back to this tab: it notices when "
                    "you're done. Plaid keeps a finished login for only 30 minutes; after that, cancel and start "
                    "again.")
PRACTICE_EARLIER_VISIT = ("The link to Plaid's page was made in an earlier visit to this page. If you've logged in "
                          "there, press I've finished logging in straight away: Plaid keeps a finished login for only "
                          "30 minutes. If not, cancel and start again.")
EXPIRED = ("INVALID_PUBLIC_TOKEN", "INVALID_LINK_TOKEN")  # the login, or the link, is too old to finish
CONNECT_AGAIN = ("A login that stopped working is fixed with Reconnect, not by connecting again. Accounts set to "
                 "Don't track can't be added later without connecting the bank again.")
SLOT_TICK = "I understand this uses one of the bank logins on my Plaid plan for good, even if I remove it later."
SANDBOX_LOCK = ("Plaid is set to Sandbox, whose banks are made up, so connecting is off for your real data. Try "
                "Sandbox on a scratch database (PLAID.md Step 8), and set PLAID_ENV=production in .env to connect "
                "your real banks here.")
DEMO_NOTE = "This is a demo: its banks are made up, so connecting is off."

# Connecting finishes by itself: login_flow asks Plaid (/link/token/get, through
# plaid_link.finish_link) every POLL_SECONDS, for POLL_FOR after Start, as long as Plaid keeps a
# finished login's public token.
POLL_SECONDS = 5
POLL_FOR = timedelta(minutes=30)
# Plaid, or the bank, busy or out of reach for now: ask again later. The first wait is BACKOFF, each
# transient error in a row waits twice as long, never past BACKOFF_CAP, plus up to JITTER of it at random.
TRANSIENT = ("NETWORK", "RATE_LIMIT_EXCEEDED", "INSTITUTION_DOWN", "INSTITUTION_NOT_RESPONDING")
PLAID_RETRY = ("INTERNAL_SERVER_ERROR", "PLANNED_MAINTENANCE")  # Plaid's own errors, which its docs say to retry
RATE_LIMITED = "RATE_LIMIT_EXCEEDED"  # Plaid's error_type for every rate limit, whatever its code
SERVER_BUSY = re.compile(r"HTTP_(429|5\d\d)")  # plaid_client's code for such an answer without an error_code
BACKOFF = timedelta(seconds=30)
BACKOFF_CAP = timedelta(minutes=5)
JITTER = 0.2
POLL_BACKOFF = "plaid_poll_backoff"  # session state: {"link_token", "errors", "until"}: transient errors in a row
POLL_STOPPED = "plaid_poll_stopped"  # session state: {"link_token", "code"}: the error that stopped the asking


def sandbox_on_real_data(plaid: Plaid | None) -> bool:
    """Sandbox keys while the app runs on the real data/money.db (PLAID.md Part 1 until Step 9).
    Sandbox's made-up accounts would be suggested for the real ones, and one Save would link them,
    storing fake rows and balances the page can't undo; so then nothing connects or syncs."""
    return (plaid is not None and plaid.env == "sandbox"
            and db.default_db_path().resolve() == db.REAL_DB_PATH.resolve())


def in_sandbox(plaid: Plaid | None) -> bool:
    """Whether connecting here is in Plaid's Sandbox, whose made-up banks have no limit on
    connections: then the page says nothing of Plaid's 10 connections or of slots (Start's caption,
    CANCEL_NOTE, NEW_TAB and EARLIER_VISIT, SLOT_NOT_FREED). With a client, its env says; with
    none (no keys yet, say), the Practice workspace is Sandbox and nothing else is. Production, the
    demo and any other environment keep the slot wording."""
    if plaid is not None:
        return plaid.env == "sandbox"
    return db.workspace_mode() and db.current_workspace() == "practice"


@dataclass(frozen=True)
class PlaidView:
    """What the Accounts page knows about Plaid in one run."""

    plaid: Plaid | None  # None until the keys are in .env, and while sandbox_lock holds
    problem: str | None  # why there's no Plaid when .env is wrong (launch_sync says it above the page)
    pending: dict | None  # plaid_link.pending_link
    items: dict[str, Item]
    links: dict[int, Link]  # by app account id
    sandbox_lock: bool = False  # sandbox_on_real_data: no Start, Reconnect, matching, Sync now or Disconnect

    def item_for(self, account_id: int) -> Item | None:
        """The connection that feeds an app account, or None for one Plaid doesn't."""
        link = self.links.get(account_id)
        return self.items[link.item_id] if link else None

    def first_card(self, item_id: str) -> int | None:
        """The first of the cards an Item feeds, as the Accounts page draws them (db.list_accounts:
        by account id), or None when it feeds none."""
        return min((account_id for account_id, link in self.links.items() if link.item_id == item_id), default=None)


def env_problem(error: ValueError) -> str:
    """What to say when plaid_client.client() refuses the .env (PLAID_ENV isn't sandbox or production)."""
    return f"{str(error).rstrip('.')}. Fix it in .env, then restart the app."


def load(conn: sqlite3.Connection) -> PlaidView:
    try:
        plaid, problem = plaid_client.client(), None
    except ValueError as error:  # PLAID_ENV isn't sandbox or production
        plaid, problem = None, env_problem(error)
    locked = sandbox_on_real_data(plaid)
    return PlaidView(
        None if locked else plaid,  # so every part that needs Plaid stays away
        problem,
        plaid_link.pending_link(conn),
        {item.item_id: item for item in plaid_sync.list_items(conn)},
        {link.account_id: link for link in plaid_sync.list_links(conn)},
        sandbox_lock=locked,
    )


# --- Sync now and the cards --------------------------------------------------------------------


def sync_now(conn: sqlite3.Connection, view: PlaidView, flash_key: str) -> None:
    """Sync now, once Plaid is set up and something is connected."""
    if view.plaid is None or not view.items:
        return
    if st.button("Sync now", key="plaid-sync-now"):
        with theme.loading("Syncing with Plaid…"):
            messages = plaid_sync.sync_messages(conn, view.plaid)
        theme.set_flash(flash_key, messages)
        st.rerun()


def clock(at: datetime) -> str:
    """3:05 PM: no leading zero (strftime's %-I doesn't work on Windows)."""
    return f"{at.hour % 12 or 12}:{at.minute:02d} {'AM' if at.hour < 12 else 'PM'}"


def synced_line(item: Item) -> str:
    """A linked card's meta line: where its rows come from and when they last came."""
    if not item.last_synced:
        return "Synced from Plaid · not synced yet"
    at = datetime.fromisoformat(item.last_synced)
    return f"Synced from Plaid · last synced {fmt_day(at.date())} {clock(at)}"


def card_status(conn: sqlite3.Connection, view: PlaidView, account_id: int, flash_key: str) -> None:
    """On a linked card: a warning when its bank wants a new login, with Reconnect, or the login
    page's buttons while that reconnection is pending."""
    item = view.item_for(account_id)
    if item is None:
        return
    broken = item.last_error == plaid_sync.LOGIN_REQUIRED
    if broken:
        theme.callout(f"{item.institution} needs you to log in again, so this account isn't syncing.", "warn")
    if view.plaid is None:
        return
    if view.pending is not None and view.pending.get("item_id") == item.item_id:
        # Each card the login feeds shows its buttons, but only the first asks Plaid by itself:
        # one caller per Item, as Plaid's guidance says, not one per card.
        poll = account_id == view.first_card(item.item_id)
        login_flow(conn, view.plaid, view.pending, str(account_id), flash_key, poll=poll)
    elif broken:
        if view.pending is not None:
            st.caption("Reconnect shows here once the connection you started is finished or cancelled.")
        elif st.button("Reconnect", key=f"plaid-reconnect-{account_id}"):
            open_login(conn, lambda: plaid_link.start_update(conn, view.plaid, item))


def card_connect(view: PlaidView, account_id: int, name: str) -> None:
    """On a hand-added investment account's card (one Plaid doesn't feed): Connect with Plaid, when
    Start could be pressed: Plaid is set up, it isn't the demo, the sandbox lock is off (view.plaid
    is None under it) and no link is pending."""
    if (view.plaid is None or view.plaid.env == "demo" or view.sandbox_lock or view.pending is not None
            or account_id in view.links):
        return
    st.button("Connect with Plaid", key=f"connect-{account_id}", on_click=connect_for, args=(account_id, name))


def connect_for(account_id: int, name: str) -> None:
    """card_connect's on_click: runs before the page does, so it may set the product radio's state.
    Investment account is chosen, the account is kept for the matching form (CONNECT_FOR), and a
    note (CONNECTING) keeps Connect with Plaid open. Both are at the top of the page, far from the
    card, so a toast (CONNECT_TOAST) says where."""
    st.session_state["plaid-product"] = "investments"
    st.session_state[CONNECT_FOR] = account_id
    theme.set_flash(CONNECT_FLASH, CONNECTING.format(name=name))
    st.toast(CONNECT_TOAST)


def _connect_for(conn: sqlite3.Connection) -> int | None:
    """The account a card's Connect with Plaid was pressed for, while it's still an unlinked
    investment account; otherwise it's dropped (linked since, or deleted)."""
    account_id = st.session_state.get(CONNECT_FOR)
    if account_id is None:
        return None
    if any(r["id"] == account_id and r["type"] == "investment" for r in plaid_link.unlinked_accounts(conn)):
        return account_id
    st.session_state.pop(CONNECT_FOR, None)
    return None


# --- Connecting --------------------------------------------------------------------------------


def _pending_here(view: PlaidView) -> bool:
    """Whether the pending link's buttons go in Connect with Plaid: a new connection, or a
    reconnection no card shows."""
    if view.pending is None:
        return False
    item_id = view.pending.get("item_id")
    return item_id is None or all(link.item_id != item_id for link in view.links.values())


def _keys_rejected(view: PlaidView) -> bool:
    """Whether Plaid refused the keys: a Start or finish this browser session (KEYS_REJECTED), or a
    connection's last sync."""
    return bool(st.session_state.get(KEYS_REJECTED)) or any(
        item.last_error == INVALID_API_KEYS for item in view.items.values()
    )


def connect_section(conn: sqlite3.Connection, view: PlaidView, page_flash: str) -> None:
    """Connect with Plaid: open while Plaid's keys are missing, the workspace has no accounts yet, a
    link is pending here, a connection waits to be matched, Plaid refused the keys (so Change Plaid
    keys, inside it, can be seen), or it has a note to show. Without keys it asks for them
    (add_keys); with them, Change Plaid keys comes last. With a wrong .env, nothing: launch_sync
    already says so above the page."""
    if view.problem:
        return
    _connect_for(conn)  # drop a card's Connect with Plaid once its account is linked, deleted or gone
    plaid = view.plaid
    demo = plaid is not None and plaid.env == "demo"  # money demo: nothing to connect or match
    unmatched = plaid_link.unlinked_items(conn) if plaid and not demo else []
    here = _pending_here(view)
    no_keys = plaid is None and not view.sandbox_lock
    # With no accounts there's nothing to do here but connect, so it stays open once the keys are
    # saved: the browser would otherwise close it, hiding "Saved your Plaid keys." and Start. A note
    # keeps it open likewise, such as that one once refused keys are pasted again.
    no_accounts = not db.list_accounts(conn)
    noted = theme.has_flash(CONNECT_FLASH)
    opened = no_keys or no_accounts or here or bool(unmatched) or _keys_rejected(view) or noted
    with st.expander("Connect with Plaid", expanded=opened):
        if view.sandbox_lock:
            theme.callout(SANDBOX_LOCK)
            return
        if plaid is None:
            add_keys()
            return
        if demo:
            theme.callout(DEMO_NOTE)
            return
        theme.show_flash(CONNECT_FLASH)
        for item in unmatched:
            matching_form(conn, plaid, item, view.pending, page_flash)
            st.divider()
        if view.pending is None:
            start(conn, plaid, view.items)
        elif here:
            login_flow(conn, plaid, view.pending, "connect", CONNECT_FLASH)
        else:
            item = view.items.get(view.pending["item_id"])
            name = item.institution if item else "a bank"
            st.caption(f"You're reconnecting {name} on its card. Finish or cancel that first to connect another.")
        # Open when Plaid refused the keys: asked again, as Start (above) may have just been refused.
        with st.expander("Change Plaid keys", expanded=_keys_rejected(view)):
            keys_form(first_time=False)


# --- Plaid's keys ------------------------------------------------------------------------------


def add_keys() -> None:
    """Connect with Plaid while this workspace has no Plaid: the keys form. In Real (workspace mode)
    with a client ID and a Sandbox secret but no Production secret, it asks for that secret alone;
    otherwise it's the first keys, with how to get them under the form."""
    theme.show_flash(CONNECT_FLASH)
    if db.workspace_mode() and db.current_workspace() == "real":
        keys = plaid_client.key_status()
        if keys.client_id and keys.sandbox and not keys.production:
            theme.callout(REAL_NEEDS_PRODUCTION)
            keys_form(first_time=False)
            return
    theme.callout(setup_intro())
    keys_form(first_time=True)
    with st.expander("How to get Plaid keys"):
        st.markdown(HOW_TO_KEYS)


def keys_form(first_time: bool) -> None:
    """Client ID, Sandbox secret and Production secret (optional), written into .env by
    plaid_client.save_keys. The first time it needs a client ID and at least one secret; after
    that, one key is enough, and blank ones keep what's there. Plaid is set up on the rerun, with
    no restart.

    No key is ever shown back: the secrets are password fields, the form empties itself when sent
    (clear_on_submit), and what was typed is dropped from the session before the rerun every send
    ends in, so a problem is said under the form on that rerun (KEYS_FLASH): a missing key, or a
    .env that can't be written, by its error's class only."""
    with st.form("plaid-keys", clear_on_submit=True, border=False):
        client_id = st.text_input("Client ID", key="plaid-key-client-id")
        sandbox = st.text_input("Sandbox secret", type="password", key="plaid-key-sandbox")
        production = st.text_input("Production secret (optional)", type="password", key="plaid-key-production")
        saved = st.form_submit_button("Save keys", key="plaid-keys-save")
    theme.show_flash(KEYS_FLASH)
    if not saved:
        return
    for key in KEY_FIELDS:
        st.session_state.pop(key, None)
    if first_time and not (client_id.strip() and (sandbox.strip() or production.strip())):
        theme.set_flash(KEYS_FLASH, [(MISSING_KEYS, "error")])
    elif not (client_id.strip() or sandbox.strip() or production.strip()):
        theme.set_flash(KEYS_FLASH, [(NO_KEY_TYPED, "error")])
    else:
        try:
            plaid_client.save_keys(client_id, sandbox, production)
        except (OSError, *db.Error) as error:  # a read-only .env, say; save_keys is all or nothing, so nothing changed
            where = "your account" if account_settings.active() else ".env"
            theme.set_flash(KEYS_FLASH, [(f"Couldn't save your keys to {where} ({type(error).__name__}).", "error")])
        else:
            st.session_state.pop(KEYS_REJECTED, None)
            theme.set_flash(CONNECT_FLASH, SAVED_KEYS)
    st.rerun()


def start(conn: sqlite3.Connection, plaid: Plaid, items: dict[str, Item]) -> None:
    """Start a new connection, with the banks already connected named, so none is connected twice.
    Outside Sandbox (in_sandbox) it says each login uses one of Plaid's 10 connections for good.
    In Real (Production) Start is off until SLOT_TICK is ticked. Streamlit drops the tick's state on
    the first whole run that doesn't draw it (one with a link pending), so once a link has started,
    Start comes back unticked."""
    product = st.radio(
        "What are you connecting?", list(PRODUCTS), format_func=PRODUCTS.get, horizontal=True, key="plaid-product"
    )
    if items:
        st.caption(f"Already connected: {plaid_sync.banks(item.institution for item in items.values())}.")
    if not in_sandbox(plaid):
        st.caption("Each bank login you connect uses one of Plaid's 10 connections, and removing it later "
                   "doesn't give it back.")
    st.caption(CONNECT_AGAIN)
    ticked = st.checkbox(SLOT_TICK, key="plaid-slot-tick") if plaid.env == "production" else True
    if st.button("Start", key="plaid-start", disabled=not ticked):
        open_login(conn, lambda: plaid_link.start_link(conn, plaid, product))


def open_login(conn: sqlite3.Connection, start_link: Callable[[], str]) -> None:
    """Start a link (plaid_link.start_link or start_update), keep its login page's address for this
    browser session, and rerun to show it. A failure shows where the button was."""
    try:
        url = start_link()
    except ValueError as error:  # another link is pending: started in another tab
        theme.callout(str(error), "error")
        return
    except PlaidError as error:
        if error.code == INVALID_API_KEYS:
            st.session_state[KEYS_REJECTED] = True  # Change Plaid keys opens
            theme.callout(KEYS_REFUSED, "warn")
        else:
            theme.callout(f"Plaid couldn't open its login page ({error.code}). Try again in a minute.", "warn")
        return
    st.session_state[LOGIN_PAGE] = {"link_token": plaid_link.pending_link(conn)["link_token"], "url": url}
    st.rerun()


def polling(pending: dict, now: datetime) -> bool:
    """Whether the page asks Plaid by itself about a pending link: for POLL_FOR after it started. A
    link started before the app kept that time (no started_at) isn't asked about; its button still
    works."""
    started = pending.get("started_at")
    return started is not None and now - datetime.fromisoformat(started) < POLL_FOR


def transient(error: PlaidError) -> bool:
    """Whether a failed ask is worth repeating later: a TRANSIENT or PLAID_RETRY code, any rate limit
    (by its error_type, as its codes vary), or an HTTP 429 or 5xx answer without Plaid's error_code."""
    return (error.code in TRANSIENT or error.code in PLAID_RETRY or error.error_type == RATE_LIMITED
            or SERVER_BUSY.fullmatch(error.code) is not None)


def backoff(errors: int, rand: Callable[[], float] = random.random) -> timedelta:
    """How long to wait after `errors` transient errors in a row (1 or more): BACKOFF, doubled for
    each after the first, at most BACKOFF_CAP, plus up to JITTER of that at random (`rand` gives a
    number from 0 to 1)."""
    doublings = min(errors - 1, 10)  # far past the cap already, and timedelta can't grow forever
    return min(BACKOFF * 2**doublings, BACKOFF_CAP) * (1 + JITTER * rand())


def _for_link(key: str, pending: dict) -> dict | None:
    """What the browser session keeps under `key` (LOGIN_PAGE, POLL_BACKOFF, POLL_STOPPED) if it's
    about the pending link; None when there's nothing, or it's about another link."""
    kept = st.session_state.get(key)
    return kept if kept and kept["link_token"] == pending["link_token"] else None


def _asking(pending: dict, now: datetime) -> bool:
    """Whether login_flow asks Plaid by itself about the pending link: while polling, until an
    error stops it."""
    return polling(pending, now) and _for_link(POLL_STOPPED, pending) is None


def _waiting(pending: dict, now: datetime) -> bool:
    """Whether a transient error's wait still holds for the pending link."""
    kept = _for_link(POLL_BACKOFF, pending)
    return kept is not None and now < kept["until"]


def _forget_link() -> None:
    """Drop what the browser session keeps about the pending link, once it's finished or cancelled."""
    for key in (LOGIN_PAGE, POLL_BACKOFF, POLL_STOPPED):
        st.session_state.pop(key, None)


def login_flow(conn: sqlite3.Connection, plaid: Plaid, pending: dict, where: str, flash_key: str, *,
               poll: bool = True) -> None:
    """A pending link: the link to Plaid's login page, I've finished logging in, and Cancel, which
    is always there. `where` keeps the keys apart (a reconnection shows on each card it feeds).

    They're drawn in a fragment which, while the page asks Plaid by itself (_asking), runs again
    every POLL_SECONDS and asks whether the login is done. Such a timed rerun runs only the
    fragment: not app.py, and not the page, whose connection is closed by then. So each run of the
    fragment sets the workspace and reads Plaid and the pending link afresh, on a connection of its
    own; `conn` and `plaid` (the page's) aren't used. With `poll` False (a reconnection's other
    cards) the fragment never asks by itself and has no timer; its button still works."""
    timed = poll and _asking(pending, datetime.now())

    @st.fragment(run_every=POLL_SECONDS if timed else None)
    def fragment(where: str, flash_key: str) -> None:
        _login_fragment(where, flash_key, timed, poll)

    fragment(where, flash_key)


def _login_fragment(where: str, flash_key: str, timed: bool, poll: bool) -> None:
    """One run of login_flow's fragment; `timed`: the page drew it with its timer on. With `poll`
    False it never asks Plaid by itself."""
    from money import workspace  # here, not at the top: workspace imports this module

    workspace.activate()  # a timed rerun runs only this fragment, never app.py
    with closing(db.connect()) as conn:
        view = load(conn)  # Plaid and the pending link as they are now, not as the page found them
        pending, plaid = view.pending, view.plaid
        if pending is None or plaid is None:
            st.rerun()  # finished or cancelled in another tab, or Plaid is gone: the whole page catches up
        now = datetime.now()
        asking = _asking(pending, now)
        if timed and not asking:
            st.rerun()  # the 30 minutes are up, or an error stopped the asking: the page drops the timer
        reconnect = "item_id" in pending
        sandbox = in_sandbox(plaid)  # plaid isn't None here: the rerun above ends the run
        if reconnect:
            earlier_visit, new_tab = RECONNECT_EARLIER_VISIT, RECONNECT_NEW_TAB
        elif sandbox:
            earlier_visit, new_tab = PRACTICE_EARLIER_VISIT, PRACTICE_NEW_TAB
        else:
            earlier_visit, new_tab = EARLIER_VISIT, NEW_TAB
        page = _for_link(LOGIN_PAGE, pending)
        url = page["url"] if page else None
        if url is None:
            theme.callout(earlier_visit)
        else:
            st.caption(new_tab)
        with st.container(horizontal=True):
            if url is not None:
                st.link_button("Log in with Plaid ↗", url, key=f"plaid-open-{where}")
            finished = st.button("I've finished logging in", key=f"plaid-finish-{where}")
            cancelled = st.button("Cancel", key=f"plaid-cancel-{where}")
        if not reconnect and not sandbox:  # a reconnection's Item stays whatever happens; Sandbox's cost nothing
            st.caption(CANCEL_NOTE)
        if cancelled:
            plaid_link.cancel_link(conn)
            _forget_link()
            st.session_state.pop(CONNECT_FOR, None)  # a card's Connect with Plaid, given up
            st.rerun()
        if finished:
            _finish(conn, plaid, pending, flash_key)
        elif (stopped := _for_link(POLL_STOPPED, pending)) is not None:
            _say_failed(stopped["code"])  # why the asking stopped, until the button has news
        elif poll and asking and not _waiting(pending, now):
            _ask(conn, plaid, pending, flash_key)


def _finish(conn: sqlite3.Connection, plaid: Plaid, pending: dict, flash_key: str) -> None:
    """I've finished logging in: ask Plaid, and say what it answered."""
    try:
        with st.spinner("Checking with Plaid…"):
            finished = plaid_link.finish_link(conn, plaid)
    except PlaidError as error:
        _failed(conn, pending, error)
        _say_failed(error.code)
        return
    if finished is None:
        theme.callout(NOT_YET)
        return
    _finished(conn, plaid, pending, finished, flash_key)


def _ask(conn: sqlite3.Connection, plaid: Plaid, pending: dict, flash_key: str) -> None:
    """The fragment's own check, made quietly: no spinner, and nothing said while Plaid isn't done.
    A transient error waits (backoff), longer for each one in a row, and any answer starts the
    count again; any other error stops the asking for this link (POLL_STOPPED) and says why."""
    try:
        finished = plaid_link.finish_link(conn, plaid)
    except PlaidError as error:
        _failed(conn, pending, error)
        if transient(error):
            waited = _for_link(POLL_BACKOFF, pending)
            errors = waited["errors"] + 1 if waited else 1
            st.session_state[POLL_BACKOFF] = {
                "link_token": pending["link_token"], "errors": errors, "until": datetime.now() + backoff(errors),
            }
            return
        _stop_asking(pending, error.code)
        _say_failed(error.code)
        return
    st.session_state.pop(POLL_BACKOFF, None)
    if finished is not None:
        _finished(conn, plaid, pending, finished, flash_key)


def _failed(conn: sqlite3.Connection, pending: dict, error: PlaidError) -> None:
    """What a failed finish does first, by the button or by itself. Once the Item is stored (only
    its accounts didn't come), the page runs again, where the matching form asks for them. When
    Plaid refuses the keys, the asking stops and the whole page runs again: Change Plaid keys sits
    outside login_flow's fragment, which a button press or a timed rerun redraws alone, so this is
    how it opens at once; the fragment then says why the asking stopped."""
    if error.code == INVALID_API_KEYS:
        st.session_state[KEYS_REJECTED] = True  # Change Plaid keys opens
    if plaid_link.pending_link(conn) is None:
        _forget_link()
        st.rerun(scope="app")
    if error.code == INVALID_API_KEYS:
        _stop_asking(pending, error.code)
        st.rerun(scope="app")


def _stop_asking(pending: dict, code: str) -> None:
    """Stop asking Plaid by itself about the pending link, keeping the error that stopped it."""
    st.session_state.pop(POLL_BACKOFF, None)
    st.session_state[POLL_STOPPED] = {"link_token": pending["link_token"], "code": code}


def _say_failed(code: str) -> None:
    """Why the pending link didn't finish, by Plaid's error code."""
    if code in EXPIRED:
        theme.callout(f"This connection can't be finished any more ({code}). Cancel, then start again.", "warn")
    elif code == INVALID_API_KEYS:
        theme.callout(FINISH_KEYS_REFUSED, "warn")
    else:
        theme.callout(f"Plaid couldn't finish the connection ({code}). Try again, or cancel and start over.", "warn")


def _finished(
    conn: sqlite3.Connection, plaid: Plaid, pending: dict, finished: plaid_link.Finished, flash_key: str
) -> None:
    """A link that finished, by the button or by itself: a reconnection syncs, and a new
    connection's accounts wait to be matched; then the whole page runs again."""
    _forget_link()
    if "item_id" in pending:  # finish_link's check is lenient: a sync shows whether the login really works again
        st.session_state.pop(_accounts_failed_key(pending["item_id"]), None)  # an unmatched one asks again
        with theme.loading("Syncing with Plaid…"):
            theme.set_flash(flash_key, plaid_sync.sync_messages(conn, plaid))
    else:
        st.session_state[_accounts_key(finished.item_id)] = finished.accounts
        theme.set_flash(flash_key, f"Connected {finished.institution}. Match each of its accounts below, then press Save.")
    st.rerun()


# --- Matching a new connection's accounts ------------------------------------------------------


_ACCOUNTS = "plaid_accounts-"  # session state, with an Item's id after it: its accounts at Plaid
_ACCOUNTS_FAILED = "plaid_accounts_failed-"  # session state, likewise: Plaid's error code for accounts_for


def _accounts_key(item_id: str) -> str:
    return f"{_ACCOUNTS}{item_id}"


def _accounts_failed_key(item_id: str) -> str:
    return f"{_ACCOUNTS_FAILED}{item_id}"


def _plaid_accounts(conn: sqlite3.Connection, plaid: Plaid, item: Item, pending: dict | None) -> list[dict] | None:
    """The Item's accounts at Plaid, asked once per browser session (finish_link's answer counts),
    or None, with a warning, when Plaid doesn't send them. A failure is remembered for the session
    too, so other reruns don't ask Plaid again: Try again does, and when the bank wants a new login,
    Reconnect fixes it (see _accounts_failed)."""
    key, failed = _accounts_key(item.item_id), _accounts_failed_key(item.item_id)
    if key not in st.session_state and failed not in st.session_state:
        try:
            st.session_state[key] = plaid_link.accounts_for(plaid, item)
        except PlaidError as error:
            st.session_state[failed] = error.code
    if failed in st.session_state:
        _accounts_failed(conn, plaid, item, pending, st.session_state[failed])
        return None
    return st.session_state[key]


def _accounts_failed(conn: sqlite3.Connection, plaid: Plaid, item: Item, pending: dict | None, code: str) -> None:
    """Why the matching form can't show, with Try again, and Reconnect when the login broke. A
    reconnection starts like one from a card; no card shows this Item, so its login page's buttons
    sit in Connect with Plaid, and finishing it forgets this failure (_finish)."""
    login = code == plaid_sync.LOGIN_REQUIRED
    text = f"Plaid couldn't send {item.institution}'s accounts ({code}), so they can't be matched yet."
    if login:
        text += f" {item.institution} needs you to log in again first: use Reconnect."
    theme.callout(text, "warn")
    with st.container(horizontal=True):
        again = st.button("Try again", key=f"plaid-accounts-retry-{item.item_id}")
        reconnect = login and pending is None and st.button(
            "Reconnect", key=f"plaid-reconnect-unmatched-{item.item_id}"
        )
    if login and pending is not None and pending.get("item_id") != item.item_id:
        st.caption("Reconnect shows here once the connection you started is finished or cancelled.")
    if again:
        st.session_state.pop(_accounts_failed_key(item.item_id), None)
        st.rerun()
    if reconnect:
        open_login(conn, lambda: plaid_link.start_update(conn, plaid, item))


def matching_form(conn: sqlite3.Connection, plaid: Plaid, item: Item, pending: dict | None, flash_key: str) -> None:
    """Where each of a new connection's accounts goes: a new app account, an unlinked one of its
    type, or nowhere. An app account is suggested only when it's the suggestion for just one row.
    When another account already has a row's name, the name a new account would get instead
    (new_account_names) shows under its choice. When the connection was started from a hand-added
    investment account's card (CONNECT_FOR) and brings exactly one investment account, that row
    goes into it by default; with more, the user chooses."""
    accounts = _plaid_accounts(conn, plaid, item, pending)
    if accounts is None:
        return
    card = _connect_for(conn)
    investments = [a["account_id"] for a in accounts if plaid_link.app_type(a) == "investment"]
    from_card = {investments[0]: card} if card is not None and len(investments) == 1 else {}
    unlinked = plaid_link.unlinked_accounts(conn)
    names = {r["id"]: r["name"] for r in unlinked}
    new_names = plaid_link.new_account_names(conn, item, accounts)
    suggested = {a["account_id"]: plaid_link.suggest_account(conn, a, item.institution) for a in accounts}
    times = Counter(suggested.values())
    st.markdown(f"<strong>{html.escape(item.institution)}</strong>", unsafe_allow_html=True)
    st.caption("Choose where each account goes. An existing account keeps its CSV rows, and Plaid adds what "
               "comes after its last CSV day.")
    with st.form(f"plaid-match-{item.item_id}", border=False):
        picks = {}
        for account in accounts:
            kind = plaid_link.app_type(account)
            same_type = [r["id"] for r in unlinked if r["type"] == kind]
            options = [SKIP] if kind is None else [plaid_link.NEW, *same_type, SKIP]
            suggestion = suggested[account["account_id"]]
            default = suggestion if suggestion is not None and times[suggestion] == 1 else options[0]
            default = from_card.get(account["account_id"], default)
            picks[account["account_id"]] = st.selectbox(
                plaid_link.label(account),
                options,
                index=options.index(default),
                format_func=lambda choice: CHOICE_LABELS.get(choice) or names[choice],
                key=f"plaid-choice-{item.item_id}-{account['account_id']}",
                disabled=kind is None,
                help=f"This {plaid_link.UNTRACKABLE}" if kind is None else None,
            )
            new_name = new_names.get(account["account_id"])
            if new_name is not None and new_name != plaid_link.label(account):
                st.caption(f'Added as "{new_name}"')
        saved = st.form_submit_button("Save", key=f"plaid-save-{item.item_id}")
    if not saved:
        return
    choices = {plaid_account_id: None if pick == SKIP else pick for plaid_account_id, pick in picks.items()}
    try:
        plaid_link.save_links(conn, item, accounts, choices)
    except ValueError as error:
        theme.callout(str(error), "error")
        return
    st.session_state.pop(_accounts_key(item.item_id), None)
    st.session_state.pop(CONNECT_FOR, None)
    tracked = sum(choice is not None for choice in choices.values())
    with theme.loading("Syncing with Plaid…"):
        messages = plaid_sync.sync_messages(conn, plaid)
    linked = f"Linked {tracked} account{'s' if tracked != 1 else ''} from {item.institution}."
    theme.set_flash(flash_key, [(linked, "note"), *messages])
    st.rerun()


# --- When the app opens ------------------------------------------------------------------------

LAUNCH_FLASH = "launch_sync"  # the launch sync's notes, above whichever page opens
SYNCED = "plaid_synced"  # session state, with the workspace after it: that workspace has had its launch sync


def _synced_key(workspace: str) -> str:
    return f"{SYNCED}-{workspace}"


def launch_sync() -> None:
    """app.py calls this before the page. Once per browser session and workspace (Practice has its
    own), sync every connection and show what happened above the page. A wrong PLAID_ENV is said on
    every run instead, and the page still draws; with no keys, nothing connected, or Sandbox keys on
    the real database (the Accounts page says why), nothing runs and nothing shows."""
    synced = _synced_key(db.current_workspace())
    if not st.session_state.get(synced):
        try:
            plaid = plaid_client.client()
        except ValueError as error:  # PLAID_ENV isn't sandbox or production
            theme.callout(env_problem(error), "error")
            return
        if plaid is not None:
            st.session_state[synced] = True  # first, so an error or a rerun mid-sync can't sync again
        if plaid is not None and not sandbox_on_real_data(plaid):
            with closing(db.connect()) as conn:
                if plaid_sync.list_items(conn):
                    with theme.loading("Syncing with Plaid…"):
                        theme.set_flash(LAUNCH_FLASH, plaid_sync.sync_messages(conn, plaid))
    theme.show_flash(LAUNCH_FLASH)


# --- Disconnect and delete ---------------------------------------------------------------------

DELETE_PENDING = "delete_workspace_pending"  # session state: the database file finish_delete deletes next run
DELETED_FLASH = "plaid_deleted_flash"  # what finish_delete did, shown near the top of the Accounts page
DELETE_CONFIRM = "delete-confirm"  # the tick's widget key, the database's path after it (delete_confirm_key)
DELETE_WHAT = ("Every connection in this workspace is removed at Plaid. Then this workspace's data file is deleted "
               "from this PC: its accounts, transactions, balances and the rules you remembered.")
FOR_GOOD = "This can't be undone."  # after DELETE_WHAT, except in Practice, whose banks are made up
SLOT_NOT_FREED = "Removing a connection doesn't give its slot back on Plaid's free plan."
DELETE_TICK = "I understand everything in this workspace is deleted"
KEYS_TO_REMOVE = "Add your Plaid keys first, so the app can remove your connections at Plaid."
FINISH_FIRST = "Finish or cancel the connection you started in Connect with Plaid first."
DELETED = "Deleted this workspace's data and removed its connections at Plaid."
HELD_OPEN = ("Your connections were removed at Plaid, but this workspace's data file couldn't be deleted ({}). "
             "Close the app's other tabs, then press Disconnect and delete again.")
SIDE_FILES = ("-journal", "-wal", "-shm")  # what SQLite can leave beside a database file


def delete_confirm_key(path: Path | str) -> str:
    """The tick's widget key for the database at `path`. Each database has its own, so a tick given
    in one workspace, which the browser can keep across the switch, never readies another's button."""
    return f"{DELETE_CONFIRM}-{path}"


def disconnect_section(conn: sqlite3.Connection, view: PlaidView) -> None:
    """Disconnect and delete, at the bottom of the Accounts page; never in the demo, nor under the
    sandbox lock (sandbox_on_real_data), where it would delete the real data/money.db. Outside
    Practice it says it can't be undone, and outside Sandbox (in_sandbox) that a removed
    connection's slot isn't given back (SLOT_NOT_FREED). The button is off until the workspace's own tick
    (delete_confirm_key) is ticked. It's also off while connections are stored but Plaid isn't set up,
    as then nothing can remove them at Plaid (with none stored it needs no keys), and while a new
    connection is pending: a login finished at Plaid but not yet in the app is an Item the app
    can't remove. A pending reconnection doesn't hold it, as its Item is stored and removed. Pressed,
    it removes every connection at Plaid (plaid_sync.remove_items). If Plaid couldn't remove one, it
    says which and deletes nothing; else the page runs again, and finish_delete deletes the
    database file before anything opens it."""
    if (view.plaid is not None and view.plaid.env == "demo") or plaid_demo.running() or view.sandbox_lock:
        return
    practice = db.workspace_mode() and db.current_workspace() == "practice"
    with st.expander("Disconnect and delete"):
        theme.callout(DELETE_WHAT if practice else f"{DELETE_WHAT} {FOR_GOOD}", "warn")
        if not in_sandbox(view.plaid):  # with no keys (view.plaid None), Practice counts as Sandbox
            st.caption(SLOT_NOT_FREED)
        ticked = st.checkbox(DELETE_TICK, key=delete_confirm_key(db.default_db_path()))
        no_plaid = bool(view.items) and view.plaid is None
        connecting = view.pending is not None and "item_id" not in view.pending  # a new connection, not a reconnect
        pressed = st.button("Disconnect and delete", key="delete-workspace",
                            disabled=not ticked or no_plaid or connecting)
        if no_plaid:
            st.caption(KEYS_TO_REMOVE)
        if connecting:
            st.caption(FINISH_FIRST)
        if not pressed:
            return
        with st.spinner("Removing your connections at Plaid…"):
            # Without Plaid the button is on only when nothing is stored: there's nothing to remove.
            results = plaid_sync.remove_items(conn, view.plaid) if view.plaid is not None else []
        failed = [f"{bank} ({code})" for bank, code in results if code is not None]
        if failed:
            refused = any(code == INVALID_API_KEYS for _, code in results)
            if refused:
                st.session_state[KEYS_REJECTED] = True  # Change Plaid keys opens on the next run
            theme.callout(f"Plaid couldn't remove {plaid_sync.banks(failed)}. Nothing was deleted. "
                          + (DELETE_KEYS_REFUSED if refused else "Try again in a minute."), "warn")
            return
        st.session_state[DELETE_PENDING] = str(db.default_db_path())
        st.rerun()


def finish_delete() -> None:
    """The Accounts page calls this first, before anything opens the database. After a Disconnect
    and delete pressed on the last run, it deletes the database file and any side files SQLite left
    beside it, then forgets what the browser session keeps about the workspace, so the page starts
    it again with a new, empty database. Plaid's keys belong to the PC, so KEYS_REJECTED stays.

    Only the current workspace's file is ever deleted: if the press was for another one (the switch
    moved, or MONEY_DB changed, before this run), nothing is. If the file can't be deleted (Windows
    can't delete one another tab has open), nothing else is either, and the page says so. Pressed
    again, the connections already removed count as removed (ITEM_NOT_FOUND)."""
    from money import workspace  # here, not at the top: workspace imports this module

    pending = st.session_state.pop(DELETE_PENDING, None)
    if pending is None:
        return
    path = Path(pending)
    if path.resolve() != db.default_db_path().resolve():
        return
    try:
        for file in (path, *(Path(f"{path}{suffix}") for suffix in SIDE_FILES)):  # the database first
            file.unlink(missing_ok=True)
    except OSError as error:
        theme.set_flash(DELETED_FLASH, [(HELD_OPEN.format(type(error).__name__), "error")])
        return
    _forget_link()
    stale = [key for key in st.session_state.keys() if key.startswith((_ACCOUNTS, _ACCOUNTS_FAILED))]
    # The workspace's notes (CONNECT_FLASH and DELETED_FLASH among them: this note is set after), its
    # launch sync, its tick (keyed as pressed, and as now, should MONEY_DB name the file another way),
    # and app.py's first page.
    ticks = (delete_confirm_key(pending), delete_confirm_key(db.default_db_path()))
    for key in (*workspace.WORKSPACE_STATE, *stale, _synced_key(db.current_workspace()), *ticks, "default_page"):
        st.session_state.pop(key, None)
    theme.set_flash(DELETED_FLASH, DELETED)
