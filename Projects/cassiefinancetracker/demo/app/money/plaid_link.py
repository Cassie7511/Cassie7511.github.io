"""Connecting a bank through Plaid's Hosted Link, matching its accounts to the app's, and
reconnecting a broken login.

- Connecting starts with `start_link`: Plaid makes a Hosted Link session (its own login page, at
  `hosted_link_url`) and the link token is kept in `meta` under PENDING_LINK, not in the browser
  session, so a refresh or a restart between logging in at Plaid and finishing in the app loses
  nothing. `start_update` does the same in update mode, for an Item whose login broke (Reconnect):
  the Item's access token goes to Plaid, never into the pending link. One link at a time: while one
  is pending, starting another raises ValueError, because after logging in at Plaid the pending link
  holds an Item that already uses a slot; only finishing it or `cancel_link` lets it go. The pending
  link also keeps when it started (`started_at`): the Accounts page asks Plaid by itself whether the
  login is done for 30 minutes from then (plaid_ui.polling).
- `finish_link` asks Plaid (/link/token/get) whether the login is done. A new link is done once a
  session has a public token: it's exchanged for an access token and the Item is stored, in the
  same transaction that clears the pending link; then Plaid's accounts are fetched for matching.
  Update mode gives no public token: any session that finished (or added an Item) is enough, and
  the Item's error is cleared. That's lenient on purpose: if the login is still broken, the next
  sync records ITEM_LOGIN_REQUIRED again. A reconnect never makes a new Item.
- An Item with no linked accounts is still waiting to be matched (`unlinked_items`): the page shows
  the matching form for each, asking Plaid for its accounts again (`accounts_for`), so a refresh
  before saving loses nothing, and neither does Plaid failing just after the exchange.
- Matching: `app_type` maps Plaid's account type to the app's (loans and the like have none and
  can't be tracked), `suggest_account` picks the likely app account at the same institution,
  `new_account_names` names the accounts "new" would make, never with a name already taken, and
  `save_links` checks every choice before writing any, then creates and links accounts.

This module never imports streamlit or the theme.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from itertools import chain, count

from money import db
from money.plaid_client import Plaid
from money.plaid_sync import Item, add_item, default_cutover, link_account, list_items, list_links

# meta key: JSON {"link_token", "product", "item_id" (update mode only), "started_at"}. A link
# started before the app kept the time has no started_at.
PENDING_LINK = "plaid_pending_link"
PRODUCTS = ("transactions", "investments")
FALLBACK_INSTITUTION = "Plaid"  # when Plaid's result doesn't name the bank
ONE_AT_A_TIME = "Finish or cancel the connection you started first."


# --- Connecting and reconnecting ---------------------------------------------------------------


def _set_pending(conn: sqlite3.Connection, pending: dict) -> None:
    with conn:
        db.set_meta(conn, PENDING_LINK, json.dumps(pending))


def _clear_pending(conn: sqlite3.Connection) -> None:
    """Doesn't commit: the caller's transaction does."""
    conn.execute("DELETE FROM meta WHERE key = ?", (PENDING_LINK,))


def _started_at(now: datetime | None) -> str:
    """When a link starts, as the pending link keeps it: local time, to the second."""
    return (now or datetime.now()).isoformat(timespec="seconds")


def _check_nothing_pending(conn: sqlite3.Connection) -> None:
    """One link at a time. Once someone has logged in at Plaid, a pending new link holds an Item
    that already counts against the plan's limit and whose public token isn't exchanged yet:
    starting another would lose that token, and the slot with it. cancel_link is the only way to
    discard a pending link."""
    if pending_link(conn) is not None:
        raise ValueError(ONE_AT_A_TIME)


def start_link(conn: sqlite3.Connection, plaid: Plaid, product: str, now: datetime | None = None) -> str:
    """Start connecting a bank for `product` ("transactions", or "investments" for Edward Jones):
    keeps the pending link, started `now` (by default, now), and returns the URL of Plaid's login
    page. Raises ValueError while another link is pending."""
    if product not in PRODUCTS:
        raise ValueError(f"Connect for one of: {', '.join(PRODUCTS)}.")
    _check_nothing_pending(conn)
    answer = plaid.create_link_token([product])
    _set_pending(conn, {"link_token": answer["link_token"], "product": product, "started_at": _started_at(now)})
    return answer["hosted_link_url"]


def start_update(conn: sqlite3.Connection, plaid: Plaid, item: Item, now: datetime | None = None) -> str:
    """Start logging in again to an Item whose login broke (update mode): keeps the pending link,
    started `now` (by default, now), and returns the URL of Plaid's login page. Raises ValueError
    while another link is pending."""
    _check_nothing_pending(conn)
    answer = plaid.create_link_token([item.product], access_token=item.access_token)
    _set_pending(conn, {"link_token": answer["link_token"], "product": item.product, "item_id": item.item_id,
                        "started_at": _started_at(now)})
    return answer["hosted_link_url"]


def pending_link(conn: sqlite3.Connection) -> dict | None:
    """The link started and not yet finished or cancelled, or None."""
    value = db.get_meta(conn, PENDING_LINK)
    return json.loads(value) if value is not None else None


def cancel_link(conn: sqlite3.Connection) -> None:
    with conn:
        _clear_pending(conn)


@dataclass(frozen=True)
class Finished:
    """A finished link: the Item, and Plaid's accounts to match (none after a reconnect)."""

    item_id: str
    institution: str
    accounts: list[dict]


def _item_add_results(session: dict) -> list[dict]:
    return (session.get("results") or {}).get("item_add_results") or []


def finish_link(conn: sqlite3.Connection, plaid: Plaid) -> Finished | None:
    """Finish the pending link if Plaid says the login is done; None while it isn't (the pending
    link stays) or when nothing is pending. Raises PlaidError when Plaid fails: before the Item is
    stored, the pending link stays, so pressing the button again retries; after (fetching the
    accounts), the Item waits in unlinked_items."""
    pending = pending_link(conn)
    if pending is None:
        return None
    sessions = plaid.get_link_token(pending["link_token"]).get("link_sessions") or []
    if "item_id" in pending:
        return _finish_update(conn, pending["item_id"], sessions)
    result = next((r for s in sessions for r in _item_add_results(s) if r.get("public_token")), None)
    if result is None:
        return None
    exchanged = plaid.exchange_public_token(result["public_token"])
    institution = (result.get("institution") or {}).get("name") or FALLBACK_INSTITUTION
    with conn:  # one transaction: add_item's own commit takes the delete with it, or its failure undoes it
        _clear_pending(conn)
        add_item(conn, exchanged["item_id"], institution, exchanged["access_token"], pending["product"])
    accounts = plaid.get_accounts(exchanged["access_token"])["accounts"]
    return Finished(exchanged["item_id"], institution, accounts)


def _finish_update(conn: sqlite3.Connection, item_id: str, sessions: list[dict]) -> Finished | None:
    if not any(s.get("finished_at") or _item_add_results(s) for s in sessions):
        return None
    with conn:
        conn.execute("UPDATE plaid_items SET last_error = NULL WHERE item_id = ?", (item_id,))
        _clear_pending(conn)
    row = conn.execute("SELECT institution FROM plaid_items WHERE item_id = ?", (item_id,)).fetchone()
    return Finished(item_id, row[0] if row else FALLBACK_INSTITUTION, [])


def unlinked_items(conn: sqlite3.Connection) -> list[Item]:
    """Items with no linked accounts, in the order they were added: still to be matched."""
    linked = {link.item_id for link in list_links(conn)}
    return [item for item in list_items(conn) if item.item_id not in linked]


def accounts_for(plaid: Plaid, item: Item) -> list[dict]:
    """Plaid's accounts for an Item (to rebuild the matching form); raises PlaidError."""
    return plaid.get_accounts(item.access_token)["accounts"]


# --- Matching accounts -------------------------------------------------------------------------

# (Plaid type, Plaid subtype) -> the app's account type; a None subtype means any subtype.
APP_TYPE = {
    ("depository", "checking"): "checking",
    ("depository", "savings"): "savings",
    ("credit", None): "credit",
    ("investment", None): "investment",
}
NEW = "new"  # a save_links choice: make a new app account for it
UNTRACKABLE = "isn't a checking, savings, credit card or investment account, so the app can't track it."


def app_type(plaid_account: dict) -> str | None:
    """The app's type for a Plaid account, or None for one the app doesn't track (a loan, say)."""
    kind, subtype = plaid_account.get("type"), plaid_account.get("subtype")
    return APP_TYPE.get((kind, subtype)) or APP_TYPE.get((kind, None))


def label(plaid_account: dict) -> str:
    """A Plaid account as the app names it: "Everyday Checking ••1234", or just the name without a mask."""
    mask = plaid_account.get("mask")
    return f"{plaid_account['name']} ••{mask}" if mask else plaid_account["name"]


def unlinked_accounts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """App accounts not linked to Plaid, in the order they were added: what a Plaid account can go into."""
    linked = {link.account_id for link in list_links(conn)}
    return [r for r in db.list_accounts(conn) if r["id"] not in linked]


def same_institution(a: str | None, b: str | None) -> bool:
    """Whether two names are one institution: ignoring case, either starts with the other (Plaid's
    "Edward Jones - U.S. Clients Access" is the app's "Edward Jones"). An empty name matches nothing."""
    a, b = (a or "").strip().casefold(), (b or "").strip().casefold()
    return bool(a and b) and (a.startswith(b) or b.startswith(a))


def suggest_account(conn: sqlite3.Connection, plaid_account: dict, institution: str) -> int | None:
    """The app account a Plaid account most likely is, among the unlinked ones of its type at the
    Item's `institution` (same_institution: Sandbox's made-up bank never suggests a real account):
    the only one, or among several, the only one whose name has its last four digits. None when
    that isn't clear."""
    kind = app_type(plaid_account)
    if kind is None:
        return None
    candidates = [r for r in unlinked_accounts(conn)
                  if r["type"] == kind and same_institution(r["institution"], institution)]
    if len(candidates) == 1:
        return candidates[0]["id"]
    mask = plaid_account.get("mask")
    named = [r for r in candidates if mask and mask in r["name"]]
    return named[0]["id"] if len(named) == 1 else None


def new_account_names(conn: sqlite3.Connection, item: Item, accounts: list[dict]) -> dict[str, str]:
    """The name "new" gives each trackable Plaid account in `accounts`, by Plaid account id, in
    order: its `label`, unless an app account or an earlier one here has that name; then the label
    with the Item's institution after it ("Plaid Checking ••0000 (First Platypus Bank)"); then the
    label with (2), (3), … after it. App account names are unique, and Plaid's test bank names its
    accounts the same at every login. Every trackable account takes a name, whatever the choices,
    so the matching form can show them before saving and save_links gives exactly these."""
    taken = {r["name"] for r in db.list_accounts(conn)}
    names = {}
    for plaid_account in accounts:
        if app_type(plaid_account) is None:
            continue
        name = label(plaid_account)
        with_bank = [f"{name} ({item.institution})"] if item.institution else []
        tries = chain([name], with_bank, (f"{name} ({n})" for n in count(2)))
        free = next(n for n in tries if n not in taken)
        names[plaid_account["account_id"]] = free
        taken.add(free)
    return names


def save_links(conn: sqlite3.Connection, item: Item, accounts: list[dict], choices: dict[str, int | str | None]) -> None:
    """Match an Item's Plaid accounts (`accounts`, as finish_link or accounts_for gave them) to app
    accounts. `choices` maps each Plaid account id to an app account id (linked with the cutover
    from default_cutover), "new" (an account named by `new_account_names`, of its app type, at the
    Item's institution, linked with no cutover: all of Plaid's history), or None (don't track; a
    missing id is the same). Every choice is checked before anything is written; a bad one raises
    ValueError with a sentence the page can show. At least one account must be tracked: an Item
    with none would stay unmatched."""
    plan = _check_choices(conn, accounts, choices)
    names = new_account_names(conn, item, accounts)
    for plaid_account, choice in plan:
        if choice == NEW:
            account_id = db.add_account(
                conn, names[plaid_account["account_id"]], app_type(plaid_account), institution=item.institution,
                source="plaid",
            )
            link_account(conn, plaid_account["account_id"], item.item_id, account_id, None)
        else:
            link_account(conn, plaid_account["account_id"], item.item_id, choice, default_cutover(conn, choice))


def _check_choices(
    conn: sqlite3.Connection, accounts: list[dict], choices: dict[str, int | str | None]
) -> list[tuple[dict, int | str]]:
    """The tracked (Plaid account, choice) pairs, in the accounts' order, or ValueError."""
    known = {a["account_id"] for a in accounts}
    for plaid_account_id in choices:
        if plaid_account_id not in known:
            raise ValueError(f"{plaid_account_id} isn't one of this connection's accounts.")
    app_accounts = {r["id"]: r for r in db.list_accounts(conn)}
    linked = {link.account_id for link in list_links(conn)}
    chosen: set[int] = set()
    plan = []
    for plaid_account in accounts:
        choice = choices.get(plaid_account["account_id"])
        if choice is None:
            continue
        name, kind = label(plaid_account), app_type(plaid_account)
        if kind is None:
            raise ValueError(f"{name} {UNTRACKABLE}")
        if choice != NEW:
            account = app_accounts.get(choice) if isinstance(choice, int) else None
            if account is None:
                raise ValueError(f"{name}: the chosen app account doesn't exist.")
            if account["type"] != kind:
                raise ValueError(f'{name} is a {kind} account, but "{account["name"]}" is a {account["type"]} account.')
            if choice in linked:
                raise ValueError(f'"{account["name"]}" is already linked to a Plaid account.')
            if choice in chosen:
                raise ValueError(f'"{account["name"]}" is chosen for more than one Plaid account.')
            chosen.add(choice)
        plan.append((plaid_account, choice))
    if not plan:
        raise ValueError("Choose at least one account to track.")
    return plan
