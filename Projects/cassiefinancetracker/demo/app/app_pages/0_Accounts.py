"""Accounts: one card per account, its name in its colour (as under the net worth) beside a colour box
that picks it and a ⚙ that hides or deletes it. The cards sit in two sections, Bank accounts and
cards, then Investments; hidden accounts' cards come after them, behind Show hidden accounts
(account_sections).
Bank and credit card accounts come only through Plaid (money/plaid_ui.py: Sync now,
Connect with Plaid, and on a linked card its last sync and Reconnect); there's no CSV import and
no import history (both removed 2026-12-03). A bank or credit card account has its balance; an
investment account (Edward Jones, added here by hand until Plaid brings it) has its values instead,
and Connect with Plaid on its card (plaid_ui.card_connect) to bring it.
Under the title, the My real banks | Practice switch (money/workspace.py), once a Sandbox key is in.
At the bottom, Disconnect and delete (plaid_ui.disconnect_section), which finishes on the next run
before the database is opened (plaid_ui.finish_delete)."""

import html
import sqlite3
from contextlib import closing
from datetime import date

import pandas as pd
import streamlit as st

from money import balances, db, plaid_demo, plaid_sync, plaid_ui, theme, workspace
from money.import_wf import parse_amount
from money.plaid_client import PlaidError
from money.totals import fmt_day, fmt_money

PAGE_FLASH = "accounts_flash"
INVESTMENT_INSTITUTION = "Edward Jones"  # the Add form's default institution
LATEST = 5  # a linked card lists only its newest snapshots: Plaid adds one every sync
CHECK = ":material/check:"  # marks the account's colour in its colour box's menu
# The Overview's session state that can name an account: its Portfolio pick, and that picker's own key.
PORTFOLIO_PICK, PORTFOLIO_WIDGET = "portfolio_pick", "portfolio_account"


def meta_line(text: str) -> str:
    return f'<div class="ns-account-meta">{html.escape(text)}</div>'


def balance_line(account: sqlite3.Row, current: balances.Balance, linked: bool = False) -> str:
    """The card's current balance (or value), or that there isn't one yet. A `linked` investment's
    card has no form to type a value into: Plaid brings it."""
    investment = account["type"] == balances.INVESTMENT
    if current.cents is None:
        if investment and linked:
            return meta_line("No value yet. Plaid fills in its value each sync.")
        return meta_line(
            "No value yet. Enter one below so it counts toward your net worth." if investment
            else "No balance yet. Set one below so this account counts toward your net worth."
        )
    label = "Value" if investment else ("Owed" if account["type"] == "credit" else "Balance")
    amount = fmt_money(balances.entered_cents(account["type"], current.cents))
    return (
        '<div class="ns-account-balance">'
        f"{html.escape(label)}"
        f'<span class="ns-account-balance-value">{html.escape(amount)}</span>'
        f"as of {html.escape(fmt_day(current.as_of))}"
        "</div>"
    )


def balance_form(conn: sqlite3.Connection, account: sqlite3.Row, default_day: date, flash_key: str) -> None:
    """Amount + "as of" day. Bank accounts need one; an investment gets a new value now and then
    (only one that isn't linked to Plaid: Plaid fills a linked one's in each sync)."""
    aid, kind, institution = account["id"], account["type"], account["institution"]
    investment = kind == balances.INVESTMENT
    label = "Value" if investment else ("Amount owed" if kind == "credit" else "Balance")
    what = label.lower()
    with st.form(f"balance-form-{aid}", clear_on_submit=True, border=False):
        amount_col, day_col, save_col = st.columns([3, 2, 2], vertical_alignment="bottom")
        amount = amount_col.text_input(label, key=f"balance-amount-{aid}", placeholder="1,234.56")
        day = day_col.date_input("As of", value=default_day, key=f"balance-day-{aid}", format="MM/DD/YYYY")
        saved = save_col.form_submit_button(f"Save {'value' if investment else 'balance'}", key=f"balance-save-{aid}")
    if investment:
        st.caption(f"Its total value on that day, from your {institution} statement or the website. "
                   "You enter values by hand for now; statement import comes later.")
    elif kind == "credit":
        st.caption(f"What you owed at the end of that day, as {institution} shows it. "
                   "The app works out every other day from this account's transactions.")
    else:
        st.caption(f"The balance {institution} shows at the end of that day. "
                   "The app works out every other day from this account's transactions.")
    if not saved:
        return
    if not amount.strip():
        theme.callout(f"Type the {what} first.", "error")
        return
    try:
        cents = parse_amount(amount)
    except ValueError:
        theme.callout(f"Not an amount: {amount}. Type it like 1,234.56.", "error")
        return
    db.set_balance(conn, aid, day, balances.stored_cents(kind, cents))
    theme.set_flash(flash_key, f"Saved {fmt_money(cents)} as the {what} on {fmt_day(day)}.")
    st.rerun()


def entered_values(
    conn: sqlite3.Connection, account: sqlite3.Row, own: list[balances.Snapshot], flash_key: str,
    limit: int | None = None,
) -> None:
    """The account's snapshots (typed in, or Plaid's), newest first, each with Delete; only the
    newest `limit` of them when given."""
    for snap in sorted(own, key=lambda s: s.as_of, reverse=True)[:limit]:
        info, action = st.columns([6, 1], vertical_alignment="center")
        amount = fmt_money(balances.entered_cents(account["type"], snap.value_cents))
        info.markdown(f"<div>{html.escape(fmt_day(snap.as_of))} · {html.escape(amount)}</div>",
                      unsafe_allow_html=True)
        if action.button("Delete", key=f"balance-delete-{account['id']}-{snap.as_of.isoformat()}"):
            db.delete_balance(conn, account["id"], snap.as_of)
            theme.set_flash(flash_key, f"Deleted the {amount} entered for {fmt_day(snap.as_of)}.")
            st.rerun()


def save_color(conn: sqlite3.Connection, account_id: int, color: str | None) -> None:
    db.set_account_color(conn, account_id, color)
    st.rerun()


def color_box(conn: sqlite3.Connection, account: sqlite3.Row) -> None:
    """The small square on the right of a card's name, in the colour the account's name wears under
    the net worth. It opens a menu of the palette's colours (theme.ACCOUNT_COLORS), the account's own
    checked, then Default, back to its type's colour. A pick is saved straight away."""
    aid, kind = account["id"], account["type"]
    current = theme.account_color_name(kind, account["color"])
    labels = theme.ACCOUNT_COLOR_LABELS
    st.html(f"<style>{theme.account_color_css(aid, current)}</style>")  # only a style, so it takes no room
    with st.popover(f"Colour: {labels[current]}", help=labels[current], key=f"color-{aid}"):
        with st.container(horizontal=True, gap="small"):
            for name in theme.ACCOUNT_COLORS:
                if st.button(labels[name], key=f"color-{aid}-{name}", help=labels[name],
                             icon=CHECK if name == current else None):
                    save_color(conn, aid, name)
        if st.button(f"Default ({labels[theme.DEFAULT_ACCOUNT_COLOR[kind]]})", key=f"color-{aid}-default"):
            save_color(conn, aid, None)


def confirm_key(account_id: int) -> str:
    """Session state: Delete account was pressed on this card, so its ⚙ asks to confirm."""
    return f"confirm-delete-{account_id}"


def ask_to_delete(account_id: int) -> None:
    st.session_state[confirm_key(account_id)] = True


def keep_account(account_id: int) -> None:
    st.session_state.pop(confirm_key(account_id), None)


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def delete_confirm(conn: sqlite3.Connection, account: sqlite3.Row, rows: int, values: int,
                   plaid_view: plaid_ui.PlaidView) -> None:
    """Delete account's second step, in the ⚙: what goes, that it can't be undone, and, for the
    last account on a Plaid login, that the login is disconnected at Plaid too
    (plaid_sync.delete_account). Plaid refusing, or no keys to ask with, deletes nothing."""
    aid, name = account["id"], account["name"]
    item = plaid_view.item_for(aid)
    last = item is not None and [a for a, link in plaid_view.links.items() if link.item_id == item.item_id] == [aid]
    warning = (f"Deletes {name} and everything saved for it: {plural(rows, 'transaction')} and "
               f"{plural(values, 'value')}. This can't be undone.")
    if last:
        warning += (f" It's the last account on your {item.institution} login, so that login is disconnected at "
                    "Plaid too.")
    theme.callout(warning, "warn")
    if st.button(f"Delete {name} for good", key=f"delete-confirm-{aid}"):
        try:
            with st.spinner("Deleting…"):
                institution = plaid_sync.delete_account(conn, plaid_view.plaid, aid)
        except PlaidError as error:
            if error.code == plaid_ui.INVALID_API_KEYS:
                st.session_state[plaid_ui.KEYS_REJECTED] = True  # Change Plaid keys opens on the next run
            theme.set_flash(PAGE_FLASH, [(f"Plaid didn't disconnect {item.institution} ({error.code}), "
                                          "so nothing was deleted.", "warn")])
        except ValueError as error:
            theme.set_flash(PAGE_FLASH, [(str(error), "warn")])
        else:
            theme.set_flash(PAGE_FLASH, f"Deleted {name}." if institution is None
                            else f"Deleted {name} and disconnected {institution} at Plaid.")
            for key in (plaid_ui.CONNECT_FOR, PORTFOLIO_PICK, PORTFOLIO_WIDGET):
                if st.session_state.get(key) == aid:
                    del st.session_state[key]
        keep_account(aid)
        st.rerun()
    st.button("Keep it", key=f"delete-cancel-{aid}", on_click=keep_account, args=(aid,))


def settings_box(conn: sqlite3.Connection, account: sqlite3.Row, rows: int, values: int,
                 plaid_view: plaid_ui.PlaidView) -> None:
    """The ⚙ after a card's colour box: Hide account, or on a hidden account's card, Show account,
    then Delete account (not in the demo), whose second step (delete_confirm) takes the menu's place.
    Hiding deletes nothing, and a hidden account keeps syncing from Plaid; its card moves under Show
    hidden accounts, at the end of the cards."""
    aid, name = account["id"], account["name"]
    hidden = bool(account["hidden"])
    if hidden:
        label, key, note = "Show account", f"show-{aid}", f"{name} is back."
    else:
        label, key = "Hide account", f"hide-{aid}"
        note = f"Hid {name}. It's under Show hidden accounts at the bottom of this page."
    demo = plaid_demo.running()
    with st.popover(":material/settings:", help="Settings", key=f"settings-{aid}"):
        if st.session_state.get(confirm_key(aid)) and not demo:
            delete_confirm(conn, account, rows, values, plaid_view)
            return
        if st.button(label, key=key):
            db.set_account_hidden(conn, aid, not hidden)
            theme.set_flash(PAGE_FLASH, note)
            st.rerun()
        if not demo:
            st.button("Delete account", key=f"delete-{aid}", on_click=ask_to_delete, args=(aid,))


def account_card(
    conn: sqlite3.Connection,
    account: sqlite3.Row,
    summary: sqlite3.Row | None,
    own: list[balances.Snapshot],
    tx: pd.DataFrame,
    plaid_view: plaid_ui.PlaidView,
) -> None:
    aid, name = account["id"], account["name"]
    flash_key = f"account_flash-{aid}"
    investment = account["type"] == balances.INVESTMENT
    linked = aid in plaid_view.links  # Plaid adds a balance (or value) every sync

    with st.container(border=True, key=f"card-account-{aid}"):
        # The name on the left, its colour box then its ⚙ on the right of the same line (never wrapped
        # under it).
        with st.container(horizontal=True, vertical_alignment="center", wrap=False, key=f"heading-{aid}"):
            st.subheader(name)
            color_box(conn, account)
            settings_box(conn, account, summary["rows"] if summary else 0, len(own), plaid_view)
        meta = f"{account['type'].capitalize()} · {account['institution']}"
        if investment:
            if own:
                days = sorted(s.as_of for s in own)
                meta += (f" · {len(own)} value{'s' if len(own) != 1 else ''}"
                         f" · {fmt_day(days[0])} to {fmt_day(days[-1])}")
        elif summary:
            meta += (
                f" · {summary['rows']} transactions"
                f" · {fmt_day(summary['first_date'])} to {fmt_day(summary['last_date'])}"
            )
        else:
            meta += " · No transactions yet."
        st.markdown(meta_line(meta), unsafe_allow_html=True)
        item = plaid_view.item_for(aid)
        if item is not None:
            st.markdown(meta_line(plaid_ui.synced_line(item)), unsafe_allow_html=True)
        theme.show_flash(flash_key)
        st.markdown(balance_line(account, balances.current_balance(account, own, tx), linked), unsafe_allow_html=True)
        plaid_ui.card_status(conn, plaid_view, aid, flash_key)

        if investment:
            if not linked:  # a linked one's values come from Plaid
                plaid_ui.card_connect(plaid_view, aid, name)  # until Plaid brings it
                with st.expander("Update value", expanded=not own):
                    balance_form(conn, account, date.today(), flash_key)
            if own:
                with st.expander(f"Past values ({len(own)})"):
                    if linked:
                        st.markdown(meta_line("Latest values. Plaid adds one each sync, and the newest one is used."),
                                    unsafe_allow_html=True)
                    entered_values(conn, account, own, flash_key, LATEST if linked else None)
            return

        last = date.fromisoformat(summary["last_date"]) if summary else date.today()
        with st.expander("Set balance"):
            balance_form(conn, account, last, flash_key)
            if own:
                note = ("Latest balances. Plaid adds one each sync, and the newest one is used." if linked
                        else "Balances you entered. The newest one is used.")
                st.markdown(meta_line(note), unsafe_allow_html=True)
                entered_values(conn, account, own, flash_key, LATEST if linked else None)


def account_sections(conn: sqlite3.Connection, accounts: list[sqlite3.Row], plaid_view: plaid_ui.PlaidView) -> None:
    """The cards: Bank accounts and cards, then Investments, each in the order the accounts were added;
    a section with no visible account isn't drawn. Hidden accounts come last, behind a toggle rather
    than in an expander: Streamlit can't put an expander inside another, and every card holds some."""
    summaries = db.account_summaries(conn)
    snapshots = balances.load_snapshots(conn)
    tx = db.load_transactions(conn)  # hidden accounts' too: their cards show their balances in full

    def section(title: str, group: list[sqlite3.Row]) -> None:
        if not group:
            return
        st.header(title)
        for account in group:
            own = [s for s in snapshots if s.account_id == account["id"]]
            account_card(conn, account, summaries.get(account["id"]), own, tx, plaid_view)

    visible = [a for a in accounts if not a["hidden"]]
    hidden = [a for a in accounts if a["hidden"]]
    section("Bank accounts and cards", [a for a in visible if a["type"] != balances.INVESTMENT])
    section("Investments", [a for a in visible if a["type"] == balances.INVESTMENT])
    if hidden and st.toggle(f"Show hidden accounts ({len(hidden)})", key="show-hidden"):
        section("Hidden accounts", hidden)


def add_account_section(conn: sqlite3.Connection) -> None:
    """An investment account whose value the user types in (Edward Jones, until Plaid brings it).
    Bank and credit card accounts come only from Connect with Plaid."""
    with st.expander("Add an investment account"):
        with st.form("add_account", clear_on_submit=True, border=False):
            name = st.text_input("Account name", key="acct_name", placeholder="Edward Jones")
            institution = st.text_input("Institution", value=INVESTMENT_INSTITUTION, key="acct_institution")
            submitted = st.form_submit_button("Add account", key="acct_submit")
        st.caption("For an investment account Plaid doesn't bring yet: you enter its value now and then, "
                   "from a statement or the website. Bank accounts and credit cards come in through "
                   "Connect with Plaid.")
        if submitted:
            if not name.strip():
                theme.callout("Account name is required.", "error")
                return
            try:
                db.add_account(conn, name.strip(), balances.INVESTMENT, institution.strip() or INVESTMENT_INSTITUTION,
                               source="statement")
            except ValueError as err:
                theme.callout(str(err), "error")
                return
            theme.set_flash(PAGE_FLASH, f"Added {name.strip()}. Enter its value in its card.")
            st.rerun()


st.title("Accounts")
plaid_ui.finish_delete()  # a Disconnect and delete pressed on the last run: before anything opens the database
workspace.switch()  # My real banks | Practice, once a Sandbox key is filled in

with closing(db.connect()) as conn:
    plaid_view = plaid_ui.load(conn)
    plaid_ui.sync_now(conn, plaid_view, PAGE_FLASH)
    theme.show_flash(PAGE_FLASH)
    theme.show_flash(plaid_ui.DELETED_FLASH)
    plaid_ui.connect_section(conn, plaid_view, PAGE_FLASH)
    accounts = db.list_accounts(conn)
    if accounts:
        account_sections(conn, accounts, plaid_view)
    else:
        theme.callout("Connect your bank accounts and credit cards with Connect with Plaid above. An investment "
                      "account Plaid doesn't bring yet, such as Edward Jones, you can add below.")
    add_account_section(conn)
    plaid_ui.disconnect_section(conn, plaid_view)
