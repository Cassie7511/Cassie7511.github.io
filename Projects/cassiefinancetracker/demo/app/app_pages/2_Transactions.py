"""Transactions: To sort first (the rows nothing could categorize, one card per merchant: pick a
category once and it's remembered for that merchant), then filter, fix a category or the Transfer
flag, save, and optionally remember a category as a rule for every transaction like it. Pending
transactions (Plaid has them; the bank hasn't posted them yet) sit above the table, read-only: the
Overview counts them already, and once posted they move into the table (the user's call 2026-12-14)."""

import hashlib
import html
import re
import sqlite3
from contextlib import closing

import streamlit as st

from money import db, pending as pending_rows, rules, sorting, theme
from money.categories import UNCATEGORIZED, Categories, load_categories
from money.rules import Rule
from money.totals import fmt_day, fmt_money, month_label
from money.views import Filters, diff_edits, editor_frame, filter_transactions

EMPTY = "No transactions yet. Connect your bank with Plaid on the Accounts page."
FLASH = "transactions_flash"
OFFERS = "remember_offers"  # categories just saved, offered as rules
DIRECTIONS = {"Money out": "out", "Money in": "in", "Both": "any"}
SKIPPED = "to_sort_skipped"  # cards skipped this browser session (their keys)
HIDDEN = "to_sort_hidden"  # the whole section folded to one line, this session
MORE = "to_sort_more"  # every card shown, not just the first few
SHOWN = 5  # cards before "Show N more"


PENDING_NOTE = ("Waiting for the bank to post them. The Overview counts them already; once posted they "
                "move to the table below, where you can change their category or tick Transfer.")


def load_waiting(conn: sqlite3.Connection, cats: Categories):
    """The pending rows, filed as the Overview files them (pending.load_pending), hidden accounts left out."""
    try:
        rule_list = rules.load_rules(conn, cats)
    except ValueError:
        rule_list = []  # the page's error callout already names the broken rule
    return pending_rows.load_pending(conn, rule_list, cats, include_hidden=False)


def pending_table(waiting) -> None:
    """The pending rows that pass the filters, read-only, under a Pending title."""
    if waiting.empty:
        return
    st.subheader("Pending", anchor=False)
    st.caption(PENDING_NOTE)
    st.dataframe(
        editor_frame(waiting).fillna({"category": "—"}),
        hide_index=True,
        width="stretch",
        key="tx_pending",
        column_config={
            "date": st.column_config.DateColumn("Date", format="MMM D, YYYY"),
            "account": st.column_config.TextColumn("Account"),
            "merchant": st.column_config.TextColumn("Merchant", width="medium"),
            "description": st.column_config.TextColumn("Description", width="medium"),
            "amount": st.column_config.NumberColumn("Amount", format="dollar"),
            "category": st.column_config.TextColumn("Category"),
            "is_transfer": st.column_config.CheckboxColumn("Transfer"),
        },
    )


def month_option(month: str | None) -> str:
    return "All months" if month is None else month_label(month)


def remember_offers(conn: sqlite3.Connection, cats: Categories) -> None:
    offers = st.session_state.get(OFFERS) or []
    if not offers:
        return
    # A remembered rule changes every matching row, hidden accounts' too, so the count takes them all.
    everything = db.load_transactions(conn, include_hidden=True)
    st.subheader("Apply to similar transactions?")
    for offer in list(offers):
        oid = offer["id"]
        with st.container(border=True, key=f"card-remember-{oid}"):
            st.markdown(
                f"You set **{offer['category']}** on `{rules.suggest_pattern(offer['description'])}`"
                f" ({fmt_money(offer['amount_cents'])}). Remember it for every match, past and future?"
            )
            left, right = st.columns([3, 2])
            pattern = left.text_input(
                "Description contains", value=rules.suggest_pattern(offer["description"]), key=f"remember-pattern-{oid}"
            )
            direction_label = right.radio(
                "Applies to",
                list(DIRECTIONS),
                index=0 if offer["amount_cents"] < 0 else 1,
                horizontal=True,
                key=f"remember-dir-{oid}",
            )
            rule = Rule(pattern, offer["category"], direction=DIRECTIONS[direction_label])
            matches = rules.count_matches(rule, everything) if pattern.strip() else 0
            st.caption(f"Matches {matches} transaction{'s' if matches != 1 else ''}.")
            save, skip, _ = st.columns([1, 1, 4])
            if save.button("Remember", key=f"remember-save-{oid}", disabled=not pattern.strip()):
                db.add_rule(conn, pattern, offer["category"], direction=rule.direction)
                changed = rules.ensure_applied(conn, cats)
                st.session_state[OFFERS] = [o for o in offers if o["id"] != oid]
                theme.set_flash(
                    FLASH, f"Remembered: “{pattern.strip().upper()}” → {offer['category']}. {changed} transactions updated."
                )
                st.rerun()
            if skip.button("Not now", key=f"remember-skip-{oid}"):
                st.session_state[OFFERS] = [o for o in offers if o["id"] != oid]
                st.rerun()


def plain(text: str) -> str:
    """Text shown as itself in st.caption, which reads Markdown: GRUBHUB*PHO isn't italics."""
    return re.sub(r"([\\`*_{}\[\]<>()#+\-.!|~$])", r"\\\1", text)


def date_span(first, last) -> str:
    if first.date() == last.date():
        return fmt_day(first.date())
    start = f"{first:%b} {first.day}" + (f", {first.year}" if first.year != last.year else "")
    return f"{start} – {fmt_day(last.date())}"


def card_heading(g: sorting.Group) -> str:
    parts = (["money in"] if g.direction == "in" else []) + [f"{g.count} ×", fmt_money(g.total_cents),
                                                             date_span(g.first, g.last)]
    return (
        f'<div class="ns-sort-head"><span class="ns-sort-name">{html.escape(g.merchant)}</span>'
        f'<span class="ns-sort-meta">{html.escape(" · ".join(parts))}</span></div>'
        f'<div class="ns-sort-example">e.g. “{html.escape(g.example)}”</div>'
    )


def sort_card(conn: sqlite3.Connection, cats: Categories, g: sorting.Group, rows) -> None:
    gid = hashlib.sha1(g.key.encode("utf-8")).hexdigest()[:10]
    with st.container(border=True, key=f"card-sort-{gid}"):
        st.markdown(card_heading(g), unsafe_allow_html=True)
        options = [None, *cats.names]
        pick, save, skip, peek = st.columns([3, 1, 1, 1.3], vertical_alignment="bottom")
        category = pick.selectbox(
            "Category", options, index=options.index(g.guess) if g.guess in options else 0,
            format_func=lambda c: "Choose…" if c is None else c, key=f"sort-pick-{gid}", label_visibility="collapsed",
        )
        just_these = st.checkbox("Just these rows (don't remember the merchant)", key=f"sort-just-{gid}")
        if category is not None and category == g.guess:
            note = "Plaid's guess. "
        else:
            note = ""
        if just_these or not g.patterns:
            note += f"Sets {'this transaction' if g.count == 1 else f'these {g.count} transactions'}; saves no rule."
        else:
            saves = ", ".join(plain(p) for p in g.patterns)
            note += f"Saves {'a rule' if len(g.patterns) == 1 else f'{len(g.patterns)} rules'}: {saves}. " \
                    "Past and future charges from it are sorted too."
        st.caption(note)
        if save.button("Save", type="primary", key=f"sort-save-{gid}", disabled=category is None):
            done = sorting.save(conn, g, category, cats, just_these=just_these or not g.patterns)
            if done.rules:
                message = f"Remembered {g.merchant} → {category}. {done.changed} transactions updated."
            else:
                message = f"Set {done.changed} transaction{'s' if done.changed != 1 else ''} to {category}."
            theme.set_flash(FLASH, message)
            st.rerun()
        if skip.button("Skip", type="tertiary", key=f"sort-skip-{gid}"):
            st.session_state[SKIPPED] = {*(st.session_state.get(SKIPPED) or set()), g.key}
            st.rerun()
        with peek.popover("Show rows", width="stretch"):
            mine = rows[rows["id"].isin(g.ids)]
            st.dataframe(
                {
                    "Date": [fmt_day(d.date()) for d in mine["date"]],
                    "Account": list(mine["account"]),
                    "Amount": [fmt_money(int(a)) for a in mine["amount_cents"]],
                    "Description": list(mine["raw_description"]),
                },
                hide_index=True,
            )


def to_sort(conn: sqlite3.Connection, cats: Categories) -> None:
    """The To sort section: one card per merchant nothing could categorize. Shows only while there's
    something to sort; Skip and Hide last for the browser session."""
    rows = sorting.load_unsorted(conn)
    skipped = st.session_state.get(SKIPPED) or set()
    groups = [g for g in sorting.to_sort(rows, cats) if g.key not in skipped]
    if not groups:
        return
    count = sum(g.count for g in groups)
    summary = (f"{len(groups)} merchant{'s' if len(groups) != 1 else ''} · {count} transaction"
               f"{'s' if count != 1 else ''} · {fmt_money(sum(g.total_cents for g in groups))}")
    if st.session_state.get(HIDDEN):
        line, show = st.columns([6, 1], vertical_alignment="center")
        line.caption(f"To sort: {summary}")
        if show.button("Show", type="tertiary", key="to-sort-show"):
            st.session_state[HIDDEN] = False
            st.rerun()
        return
    head, hide = st.columns([6, 1], vertical_alignment="bottom")
    head.subheader("To sort")
    if hide.button("Hide", type="tertiary", key="to-sort-hide"):
        st.session_state[HIDDEN] = True
        st.rerun()
    st.caption(f"{summary}. Pick a category once per merchant: it's remembered for that merchant.")
    shown = groups if st.session_state.get(MORE) else groups[:SHOWN]
    for g in shown:
        sort_card(conn, cats, g, rows)
    if len(groups) > len(shown):
        if st.button(f"Show {len(groups) - len(shown)} more", key="to-sort-more"):
            st.session_state[MORE] = True
            st.rerun()


def rules_list(conn: sqlite3.Connection, cats: Categories) -> None:
    saved = db.list_rules(conn)
    with st.expander(f"Category rules ({len(saved)} remembered)"):
        st.caption(
            "Checked in order, first match wins: rules remembered here, then your own rules.local.yaml, "
            "then the general rules.yaml, then Plaid's own category when Plaid is sure of it. "
            "A category you set by hand always stays."
        )
        if not saved:
            st.caption("Nothing remembered yet. Set a category above, save, and choose Remember.")
        directions = {v: k for k, v in DIRECTIONS.items()}
        for r in saved:
            info, action = st.columns([6, 1], vertical_alignment="center")
            info.markdown(f"`{r['pattern']}` → **{r['category']}** · {directions.get(r['direction'], 'Both')}")
            if action.button("Delete", key=f"rule-delete-{r['id']}"):
                db.delete_rule(conn, r["id"])
                changed = rules.ensure_applied(conn, cats)
                theme.set_flash(FLASH, f"Deleted the rule for “{r['pattern']}”. {changed} transactions updated.")
                st.rerun()


st.title("Transactions")
theme.show_flash(FLASH)

with closing(db.connect()) as conn:
    cats = load_categories()
    problem = rules.ensure_applied_or_error(conn, cats)
    if problem:
        theme.callout(problem, "error")
    df = db.load_transactions(conn, include_hidden=False)  # the accounts the user hid are left out
    waiting = load_waiting(conn, cats)
    if df.empty and waiting.empty:
        theme.callout(EMPTY)
        st.page_link("app_pages/0_Accounts.py", label="Open Accounts", icon=":material/account_balance:")
        st.stop()

    remember_offers(conn, cats)
    to_sort(conn, cats)
    months = sorted(set(df["date"].dt.strftime("%Y-%m")) | set(waiting["date"].dt.strftime("%Y-%m")), reverse=True)

    c_month, c_accounts, c_categories, c_search, c_toggle = st.columns(
        [1.5, 1.5, 1.5, 1.8, 1.4], vertical_alignment="bottom"
    )
    filters = Filters(
        month=c_month.selectbox("Month", [None, *months], index=1, format_func=month_option, key="tx_month"),
        accounts=c_accounts.multiselect("Accounts", sorted(set(df["account"]) | set(waiting["account"])),
                                         key="tx_accounts"),
        categories=c_categories.multiselect("Categories", [*cats.names, UNCATEGORIZED], key="tx_categories"),
        search=c_search.text_input("Search", placeholder="Search descriptions", key="tx_search"),
        show_transfers=c_toggle.toggle("Show transfers", value=True, key="tx_transfers"),
    )

    waiting_shown = filter_transactions(waiting, filters)
    pending_table(waiting_shown)
    if not waiting_shown.empty:
        st.subheader("Posted", anchor=False)
    filtered = filter_transactions(df, filters)
    st.caption(f"{len(filtered)} transactions. Save before changing filters.")
    if filtered.empty:
        theme.callout("No transactions match these filters.")
    else:
        before = editor_frame(filtered)
        editor_key = "tx_editor-" + hashlib.sha1(repr(filters).encode("utf-8")).hexdigest()[:10]
        after = st.data_editor(
            before,
            key=editor_key,
            hide_index=True,
            num_rows="fixed",
            width="stretch",
            disabled=["date", "account", "merchant", "description", "amount"],
            column_config={
                "date": st.column_config.DateColumn("Date", format="MMM D, YYYY"),
                "account": st.column_config.TextColumn("Account"),
                "merchant": st.column_config.TextColumn("Merchant", width="medium"),
                "description": st.column_config.TextColumn("Description", width="medium"),
                "amount": st.column_config.NumberColumn("Amount", format="dollar"),
                "category": st.column_config.SelectboxColumn("Category", options=list(cats.names)),
                "is_transfer": st.column_config.CheckboxColumn("Transfer"),
            },
        )

        if st.button("Save changes", type="primary", key="tx_save"):
            category_changes, transfer_changes = diff_edits(before, after)
            for txn, category in category_changes.items():
                db.set_category(conn, txn, category)
            for txn, is_transfer in transfer_changes.items():
                db.set_transfer(conn, txn, is_transfer)
            n = len(category_changes) + len(transfer_changes)
            if n == 0:
                theme.callout("Nothing to save.")
            else:
                by_id = filtered.set_index("id")
                new_offers = [
                    {
                        "id": txn,
                        "description": by_id.at[txn, "raw_description"],
                        "amount_cents": int(by_id.at[txn, "amount_cents"]),
                        "category": category,
                    }
                    for txn, category in category_changes.items()
                    if category is not None
                ]
                kept = [o for o in st.session_state.get(OFFERS) or [] if o["id"] not in category_changes]
                st.session_state[OFFERS] = kept + new_offers
                theme.set_flash(FLASH, f"Saved {n} change{'s' if n != 1 else ''}.")
                st.rerun()

    rules_list(conn, cats)
