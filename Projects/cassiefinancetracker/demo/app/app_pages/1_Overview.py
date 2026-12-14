"""Overview: net worth today, then income, rent & utilities, spending, money invested and the
investments' value for a month or a longer period (3, 6 or 12 months, or all time), plus what the
money was made of and how it moved: savings rate and other stats, the portfolio (its value against
your deposits, then what it holds: a summary box and a tile per position), a breakdown (donut or bars, and a table of the transactions behind it),
recurring charges, then top merchants (collapsed). Pending transactions count in the totals and charts
from the day Plaid sees them (money/pending.py), and in net worth through the balances, once."""

from contextlib import closing
from datetime import date

import pandas as pd
import streamlit as st

from money import analytics, balances, db, holdings, pending as pending_rows, plaid_sync, rules, theme
from money.categories import load_categories
from money.charts import (
    breakdown_bars,
    donut_chart,
    portfolio_chart,
    slot_style,
)
from money.totals import (
    PERIODS,
    classify_rows,
    fmt_day,
    fmt_money,
    fmt_signed,
    last_n_months,
    month_label,
    month_totals,
    months_with_data,
    period_sum,
    period_window,
    span,
)

EMPTY = "No transactions yet. Connect your bank with Plaid on the Accounts page."
PERIOD_SETTING = "overview_period"  # remembered between visits (meta table)
TILES = (
    ("Income", "income"),
    ("Rent & utilities", "housing"),
    ("Spending", "spending"),
    ("Invested", "investing"),  # money put into investments; Investment gains goes beside it
    ("Net", "net"),
)
CHART_CONFIG = {"displayModeBar": False}
CHART_FORMS = ("Donut", "Bars")
BREAKDOWN_KEY = "breakdown"
ALL = 0  # the Account picker's All: not None, which Streamlit treats as an empty box; account ids start at 1
PICK = "portfolio_pick"  # the Portfolio's Account pick (an account id, or ALL), for the browser session
RECURRING_SHOWN = 6  # recurring tiles before "Show N more" (the user's call 2026-12-13)
PICKER_WIDTH = 320  # px: the Account picker is about as wide as the value box under it, not the page
ITEMS_HEIGHT = 300  # px: the Breakdown's transactions table scrolls past this, about as tall as the donut
PART_CLICKS = "breakdown_part_clicks"  # bumped per click on a chart part: the chart's key, so it starts unselected
PART_HEIGHT = 420  # px: the part popup's table scrolls past this
CHART_TITLE = "Totals"  # the Breakdown chart's title, beside Purchases: the sums, not the rows
ITEMS_TITLE = {"Income by source": "Income", "Rent & utilities": "Payments"}  # the table's title; else Purchases


def remember_period(period: str) -> None:
    with closing(db.connect()) as conn, conn:
        db.set_meta(conn, PERIOD_SETTING, period)


def names(items: tuple[str, ...]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def net_worth_figure(nw: balances.NetWorth, accounts) -> None:
    """Everything added together, as of the latest day the app knows of, then each account's value on
    its own line (checking, savings, credit, investment), its name in the account's colour (`accounts`
    are db.list_accounts' rows, which hold the colour chosen). It doesn't follow Show. Checking and
    savings count their pending transactions, and a note says how much."""
    rows: list[tuple[str, str, str]] = []
    chosen = {a["id"]: a["color"] for a in accounts}
    if nw.total_cents is None:
        value = "—"
        notes = [
            "No balances yet. Each account's balance comes in when it syncs; "
            "see the Accounts page."
        ]
    else:
        value = fmt_money(nw.total_cents)
        rows = [
            (p.name + (f" on {fmt_day(p.as_of)}" if p.type == balances.INVESTMENT and p.as_of != nw.as_of else ""),
             fmt_money(p.cents), theme.account_color(p.type, chosen.get(p.account_id)))
            for p in balances.in_account_order(nw.parts)
        ]
        notes = [f"as of {fmt_day(nw.as_of)}"]
        waiting = [p for p in balances.in_account_order(nw.parts) if p.pending_cents]
        if waiting:
            notes.append("Includes pending: " + ", ".join(f"{p.name} {fmt_money(p.pending_cents)}" for p in waiting) + ".")
        if nw.missing:
            notes.append(f"Not counted: {names(nw.missing)} (no balance yet). It comes in with the next sync; see the Accounts page.")
    st.markdown(theme.hero_html("Net worth", value, theme.current().net_worth, notes, rows), unsafe_allow_html=True)


def investment_gains_tile(accounts, snapshots, flows: pd.DataFrame, start: date, end: date) -> str:
    """What the investments gained over the period (the user's call 2026-12-13, in the Investment
    value tile's place): the value's change from `start` to `end` less the deposits in between, the
    Portfolio's Market over those days. Sage when up, red when down, the sign saying it too."""
    p = balances.portfolio(accounts, snapshots, flows, "All", between=(start, end))
    if not [a for a in accounts if a["type"] == balances.INVESTMENT]:
        return theme.kpi_tile("Investment gains", "—", theme.current().investment_value,
                              note="No investment accounts yet")
    if p is None:
        return theme.kpi_tile("Investment gains", "—", theme.current().investment_value,
                              note=f"No value by {fmt_day(end)}")
    gain = p.market_cents
    color = theme.palette()["red"] if gain < 0 else theme.current().investment_value
    note = f"Deposits {fmt_money(p.added_cents)} · value {fmt_money(p.value_cents)}"
    return theme.kpi_tile("Investment gains", fmt_signed(gain), color, note=note)


def keep_pick() -> None:
    """The Account picker's on_change: keep the pick for the browser session. A box cleared to
    nothing (None) goes back to All."""
    if st.session_state["portfolio_account"] is None:
        st.session_state["portfolio_account"] = ALL
    st.session_state[PICK] = st.session_state["portfolio_account"]


def account_pick(accounts, snapshots) -> int | None:
    """The Portfolio's Account picker; returns the investment account picked, or None for All. Its
    options are the investment accounts with a value, so it's drawn only for two or more: with one,
    All would show the same thing. The pick outlasts the page (a widget's own state doesn't). A
    kept pick that's no longer an option, or anything that isn't one, means All."""
    valued = {s.account_id for s in snapshots}
    names = {a["id"]: a["name"] for a in accounts if a["type"] == balances.INVESTMENT and a["id"] in valued}
    if len(names) < 2:
        return None
    ids = [ALL, *names]
    kept = st.session_state.get(PICK)
    picked = st.selectbox(
        "Account", ids, index=ids.index(kept) if kept in names else 0,
        format_func=lambda i: "All" if i == ALL else names[i], key="portfolio_account", on_change=keep_pick,
        width=PICKER_WIDTH,
    )
    return picked if picked in names else None


def holdings_box(box, held: pd.DataFrame, before: pd.DataFrame, p: balances.Portfolio, head: str) -> bool:
    """At the top of the Portfolio (the user's calls, 2026-12-13): the value box (`head`: its value,
    change over the range, deposits and market) with what the picked accounts hold under it, from
    their newest holdings snapshots (day's gain, total gain, cash, positions), and a small tile per
    position beside it, the same security across accounts as one, and the day they're for. When the holdings are for the chart's last day and don't add up to its
    value, a Not itemized tile makes up the rest. False (nothing drawn) without holdings."""
    if held.empty:
        return False
    positions = holdings.positions(held, before)
    same_day = set(held["as_of"]) == {p.end.isoformat()}
    gap = holdings.not_itemized_cents(held, p.value_cents) if same_day else None
    box.markdown(holdings.boxes_html(positions, holdings.summary(positions, p.value_cents if same_day else None),
                                     gap, head), unsafe_allow_html=True)
    box.caption(holdings.source_line(held))
    theme.holdings_wheel(box)
    return True


def portfolio_section(accounts, snapshots, flows: pd.DataFrame, held: pd.DataFrame, before: pd.DataFrame) -> None:
    """The investment accounts like a trading app: an Account picker (All, or one of them), a boxed
    headline (the value, its change over the range, and how much of that was deposits versus the
    market) with what the picked accounts hold under it and their tiles beside it (holdings_box:
    `held` and `before`, db.latest_holdings' newest and previous; without holdings, the box alone). Then a range picker of
    its own (it doesn't follow Show) and the chart. `flows` is balances.deposits'; a row that's no
    one account's counts only in All."""
    if balances.portfolio(accounts, snapshots, flows, "All") is None:
        theme.callout(
            "No investment values yet. Connect an investment account, such as Edward Jones, "
            "on the Accounts page."
        )
        return
    picked = account_pick(accounts, snapshots)
    if picked is not None:
        accounts, flows = [a for a in accounts if a["id"] == picked], flows[flows["account_id"] == picked]
    picked_ids = [a["id"] for a in accounts]
    held, before = held[held["account_id"].isin(picked_ids)], before[before["account_id"].isin(picked_ids)]
    box = st.container()  # filled once the range is known, but shown above the range picker
    key = st.segmented_control(
        "Range", balances.PORTFOLIO_RANGES, default="1Y", required=True, key="portfolio_range",
        label_visibility="collapsed",
    ) or "1Y"
    p = balances.portfolio(accounts, snapshots, flows, key)

    label = p.accounts[0] if len(p.accounts) == 1 else "Portfolio value"
    since = f"since {fmt_day(p.start)}"
    if p.change_cents:
        ratio = f" ({p.change_ratio:+.1%})" if p.change_ratio is not None else ""
        change, direction = f"{fmt_signed(p.change_cents)}{ratio} {since}", (
            "up" if p.change_cents > 0 else "down")
    else:
        change, direction = f"No change {since}", None
    deposits = f"Deposits {fmt_money(p.added_cents)}"  # net: money that came back lowers it
    head = theme.holdings_head_html(f"{label} · {fmt_day(p.end)}", fmt_money(p.value_cents),
                                    theme.current().investment_value, change, direction,
                                    note=f"{deposits} · Market {fmt_signed(p.market_cents)}")
    if not holdings_box(box, held, before, p, head):
        box.markdown(
            theme.price_tile(f"{label} · {fmt_day(p.end)}", fmt_money(p.value_cents),
                             theme.current().investment_value, change, direction,
                             note=f"{deposits} · Market {fmt_signed(p.market_cents)}"),
            unsafe_allow_html=True,
        )
    show_chart(
        portfolio_chart(p),
        f"{label}, {fmt_day(p.start)} to {fmt_day(p.end)}: value from "
        f"{fmt_money(p.start_cents)} to {fmt_money(p.value_cents)}; {deposits.lower()}, "
        f"and the market {fmt_signed(p.market_cents)}.",
    )
    v = p.values
    with st.expander("Table view"):
        st.dataframe(
            pd.DataFrame({
                "Date": [fmt_day(d) for d in v["date"]],
                "Value": [fmt_money(int(c)) for c in v["value_cents"]],
                "Deposits": [fmt_money(int(c)) for c in v["deposits_cents"]],
                "Market": [fmt_signed(int(c)) for c in v["market_cents"]],
            }),
            hide_index=True,
            width="stretch",
            column_config=money_columns("Value", "Deposits", "Market"),
        )


def show_chart(fig, alt: str, key: str | None = None) -> None:
    st.plotly_chart(fig, theme=None, width="stretch", config=CHART_CONFIG, alt=alt, key=key)


def money_columns(*names: str) -> dict:
    """Dollar amounts (fmt_money text) line up on the right, like numbers."""
    return {name: st.column_config.TextColumn(name, alignment="right") for name in names}


def small_tiles(kpis: analytics.Kpis, swatch: str | None) -> None:
    rate = kpis.savings_rate
    change = kpis.change
    if change is None:
        change_value, change_note = "—", "Nothing earlier to compare"
    else:
        average = "monthly average " if len(change.previous_months) > 1 else ""
        change_value, change_note = f"{change.ratio:+.0%}", f"{average}vs {span(change.previous_months)}"
    tiles = (
        ("Savings rate", f"{rate:.0%}" if rate is not None else "—",
         "Net ÷ income" if rate is not None else "No income this period", None),
        ("Daily spending", fmt_money(kpis.daily_spending_cents),
         f"Average over {kpis.days} days" if kpis.days else None, None),
        ("Biggest category", kpis.biggest_category or "—",
         f"{fmt_money(kpis.biggest_cents)}, {kpis.biggest_share:.0%} of spending"
         if kpis.biggest_category else "No spending this period", swatch),
        ("Spending change", change_value, change_note, None),
    )
    for col, (label, value, note, color) in zip(st.columns(len(tiles)), tiles):
        col.markdown(
            theme.kpi_tile(label, value, theme.palette()["text"], note=note, small=True, swatch=color),
            unsafe_allow_html=True,
        )


def breakdown_alt(b: analytics.Breakdown, when: str) -> str:
    parts = "; ".join(
        f"{label} {fmt_money(int(cents))} ({share:.0%})"
        for label, cents, share in zip(b.rows["label"], b.rows["amount_cents"], b.rows["share"])
    )
    return f"{b.name}, {when}: {fmt_money(b.total_cents)} {b.total_label}. {parts}."


def breakdown_items_table(name: str, tx: pd.DataFrame, months: list[str]) -> None:
    """Under the Breakdown's picker (the user's call 2026-12-14): every transaction behind it, in a
    table that scrolls under a title, with a dropdown beside it for newest first or biggest first. The dates and amounts are real dates and
    numbers, so clicking a column's header sorts it right too."""
    items = analytics.breakdown_items(name, tx, months)
    if items.empty:
        return
    biggest = "Largest" if name == "Income by source" else "Most expensive"
    head = st.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center",
                        key=f"{BREAKDOWN_KEY}_items_head")  # theme.css makes its title smaller than the header
    head.subheader(ITEMS_TITLE.get(name, "Purchases"), anchor=False)
    order = head.selectbox(
        "Sort by", analytics.ITEM_ORDERS, index=0, key=f"{BREAKDOWN_KEY}_order",
        format_func=lambda o: "Recent" if o == "recent" else biggest, label_visibility="collapsed",
        width=200,  # fits "Most expensive" without cutting it off
    ) or "recent"
    items = analytics.breakdown_items(name, tx, months, order)
    items_dataframe(items, key=f"{BREAKDOWN_KEY}_items", height=ITEMS_HEIGHT)
    st.caption(transactions_count(items))


def transactions_count(items: pd.DataFrame) -> str:
    return f"{len(items)} transaction{'s' if len(items) != 1 else ''}"


def items_dataframe(items: pd.DataFrame, key: str, height: int | str = "auto") -> None:
    """breakdown_items' rows as a table: real dates and numbers, so a header click sorts them right."""
    frame = pd.DataFrame({
        "Date": items["date"].dt.date,
        "Merchant": items["merchant"],
        "Amount": items["amount_cents"] / 100,  # before Category: it's the one to keep in sight when narrow
        "Category": items["category"],
    })
    st.dataframe(
        frame,
        hide_index=True,
        width="stretch",
        height=height,
        key=key,
        column_config={
            "Date": st.column_config.DateColumn("Date", format="MMM D, YYYY"),
            "Amount": st.column_config.NumberColumn("Amount", format="dollar"),
        },
    )


ALL_PARTS = "All"  # the popup dropdown's first choice: every transaction behind the breakdown


def show_part(b: analytics.Breakdown, label: str, tx: pd.DataFrame, cats, months: list[str], when: str) -> None:
    """A popup of the transactions behind one part of a breakdown (the user's call 2026-12-14: click
    a slice or a bar, or the Income, Rent & utilities or Spending tile, which opens on All), biggest
    first, with a dropdown to move to another part while it's open."""
    parts = [ALL_PARTS, *(str(l) for l in b.rows["label"])]

    def body() -> None:
        picked = st.selectbox("Part", parts, index=parts.index(label) if label in parts else 0,
                              key=f"{BREAKDOWN_KEY}_part_pick", label_visibility="collapsed")
        items = (analytics.breakdown_items(b.name, tx, months, "largest") if picked == ALL_PARTS
                 else analytics.part_items(b, picked, tx, cats, months))
        popup_table(items, when)

    st.session_state.pop(f"{BREAKDOWN_KEY}_part_pick", None)  # each click opens on the part clicked
    st.dialog(b.name, width="large")(body)()


def popup_table(items: pd.DataFrame, when: str) -> None:
    """A popup's caption (the period, the count, the total) and its table."""
    total = int(items["amount_cents"].sum())
    st.caption(f"{when} · {transactions_count(items)} · {fmt_money(total)}")
    items_dataframe(items, key=f"{BREAKDOWN_KEY}_part_items", height=min(PART_HEIGHT, 38 + 35 * max(len(items), 1)))


TILE_BREAKDOWN = {"income": "Income by source", "housing": "Rent & utilities", "spending": "Spending by category"}
KIND_NAMES = {"income": "Income", "housing": "Rent & utilities", "spending": "Spending", "investing": "Invested"}


def show_tile(key: str, label: str, tx: pd.DataFrame, cats, months: list[str], when: str) -> None:
    """A click on an Overview tile's number (the user's call 2026-12-14): a popup of where it comes
    from. Income, Rent & utilities and Spending open their breakdown's popup on All; Invested and Net
    list their transactions; Net's in two tables, money in on the left and money out on the right."""
    if key in TILE_BREAKDOWN:
        show_part(analytics.breakdown(TILE_BREAKDOWN[key], tx, cats, months), ALL_PARTS, tx, cats, months, when)
        return
    items = analytics.tile_items(key, tx, months)
    body = (lambda: net_tables(items, when)) if key == "net" else (lambda: popup_table(items, when))
    st.dialog(label, width="large")(body)()


def net_tables(items: pd.DataFrame, when: str) -> None:
    """Net's popup (the user's call 2026-12-14): money in on the left, money out on the right, each
    with its count and total, biggest first; the two totals add up to Net."""
    st.caption(f"{when} · Net {fmt_money(int(items['amount_cents'].sum()))}")
    sides = (("Money in", items[items["amount_cents"] > 0], "net_in"),
             ("Money out", items[items["amount_cents"] < 0], "net_out"))
    for col, (title, rows, key) in zip(st.columns(2, gap="medium"), sides):
        with col:
            st.subheader(title, anchor=False)
            st.caption(f"{transactions_count(rows)} · {fmt_money(int(rows['amount_cents'].sum()))}")
            st.dataframe(
                pd.DataFrame({
                    "Date": rows["date"].dt.date,
                    "Merchant": rows["merchant"],
                    "Amount": rows["amount_cents"] / 100,
                    "Type": [KIND_NAMES.get(k, k) for k in rows["kind"]],
                }),
                hide_index=True, width="stretch", key=f"{BREAKDOWN_KEY}_{key}",
                height=min(PART_HEIGHT, 38 + 35 * max(len(rows), 1)),
                column_config={
                    "Date": st.column_config.DateColumn("Date", format="MMM D"),
                    "Amount": st.column_config.NumberColumn("Amount", format="dollar"),
                },
            )


def show_gains(label: str, accounts, snapshots, flows: pd.DataFrame, start: date, end: date, when: str) -> None:
    """A click on Investment gains: the value at each end of the period, the deposits in between,
    and the market (the gain) that's left, then each deposit."""
    p = balances.portfolio(accounts, snapshots, flows, "All", between=(start, end))

    def body() -> None:
        if p is None:
            st.caption("No investment value in this period yet.")
            return
        st.caption(when)
        st.dataframe(
            pd.DataFrame({
                "": [f"Value on {fmt_day(p.start)}", "Deposits", "Market (the gain)", f"Value on {fmt_day(p.end)}"],
                "Amount": [fmt_money(p.start_cents), fmt_signed(p.added_cents), fmt_signed(p.market_cents),
                           fmt_money(p.value_cents)],
            }),
            hide_index=True, width="stretch", column_config=money_columns("Amount"),
        )
        days = pd.to_datetime(flows["date"]).dt.date
        moved = flows[(days > p.start) & (days <= p.end)].sort_values("date", ascending=False)
        if not moved.empty:
            names = {a["id"]: a["name"] for a in accounts}
            st.subheader("Deposits", anchor=False)
            st.dataframe(
                pd.DataFrame({
                    "Date": pd.to_datetime(moved["date"]).dt.date,
                    "Account": [names.get(i, "—") if pd.notna(i) else "—" for i in moved["account_id"]],
                    "Amount": moved["cents"] / 100,
                }),
                hide_index=True, width="stretch",
                column_config={
                    "Date": st.column_config.DateColumn("Date", format="MMM D, YYYY"),
                    "Amount": st.column_config.NumberColumn("Amount", format="dollar"),
                },
            )

    st.dialog(label, width="large")(body)()


def tile_grid(tiles: list[tuple[str, str, str]]) -> str | None:
    """The Overview's tiles, each (key, label, kpi_tile html), with an invisible button over each
    (theme.css: st-key-kpi_open_*) so a click anywhere on a tile opens its popup. Returns the key of
    the tile clicked this run, if any."""
    opened = None
    wrap = st.container(key="kpi_wrap")
    grid = wrap.container(key="kpi_tiles")
    for key, label, tile in tiles:
        cell = grid.container(key=f"kpi_tile_{key}")
        cell.markdown(tile, unsafe_allow_html=True)
        if cell.button(f"Show where {label} comes from", key=f"kpi_open_{key}"):
            opened = key
    return opened


def clicked_part(event, rows: pd.DataFrame) -> str | None:
    """The label of the chart part a click picked (`rows`: the chart's parts, in drawing order)."""
    points = (event or {}).get("selection", {}).get("points", []) if event else []
    if not points:
        return None
    point = points[0]
    data = point.get("customdata")
    if isinstance(data, (list, tuple)) and data and isinstance(data[-1], (int, float)):
        index = data[-1]  # the donut's click targets carry their slice's row (charts._donut_targets); JSON may make it 2.0
    else:
        index = point.get("point_index", point.get("point_number"))  # a bar: its row
    if index is None or not 0 <= int(index) < len(rows):
        return None
    return str(rows["label"].iloc[int(index)])


def breakdown_panel(tx: pd.DataFrame, cats, months: list[str], when: str) -> None:
    """The one Breakdown (the user's call 2026-12-13; it was two panels side by side): its
    transactions table on the left, and on the right the picker and the Donut | Bars toggle in a
    row above the chart (the user's call 2026-12-14). On a phone the columns stack, table first."""
    table, chart = st.columns([2, 3], gap="large")
    # A title row like the table's (Purchases), its controls on the right (the user's call 2026-12-14).
    head = chart.container(horizontal=True, horizontal_alignment="distribute", vertical_alignment="center",
                           key=f"{BREAKDOWN_KEY}_chart_head")
    head.subheader(CHART_TITLE, anchor=False)
    pickers = head.container(horizontal=True, vertical_alignment="center", width="content")
    name = pickers.selectbox("Breakdown", analytics.BREAKDOWNS, index=0, key=BREAKDOWN_KEY,
                             label_visibility="collapsed", width=260)
    form = pickers.segmented_control(
        "Chart", CHART_FORMS, default="Donut", required=True, key=f"{BREAKDOWN_KEY}_chart",
        label_visibility="collapsed",
    ) or "Donut"
    b = analytics.breakdown(name, tx, cats, months)
    notes = [b.caption] if b.caption else []
    if not b.is_empty and form == "Donut" and (b.rows["amount_cents"] < 0).any():
        notes.append("A part below zero (more came back than went out) can't be a slice; Bars shows it.")
    for note in notes:
        chart.caption(note)
    with table:
        breakdown_items_table(name, tx, months)
    with chart:
        if b.is_empty:
            theme.callout(b.empty)
            return
        # A click selects a part; its popup opens once, and the chart comes back with a fresh key
        # (no selection) on the next run, so the popup doesn't reopen and the same part clicks again.
        clicks = st.session_state.get(PART_CLICKS, 0)
        event = st.plotly_chart(
            donut_chart(b) if form == "Donut" else breakdown_bars(b), theme=None, width="stretch",
            config=CHART_CONFIG, alt=breakdown_alt(b, when), key=f"{BREAKDOWN_KEY}_figure_{clicks}",
            on_select="rerun", selection_mode="points",
        )
        drawn = b.rows[b.rows["amount_cents"] > 0] if form == "Donut" else b.rows  # what charts.py draws
        label = clicked_part(event, drawn)
        if label is not None:
            st.session_state[PART_CLICKS] = clicks + 1
            show_part(b, label, tx, cats, months, when)
        chart.caption("Click a part to see its transactions.")


theme.register_plotly_template()  # app.py applies the theme; this is for the charts when the page runs alone (tests)
def next_due_text(next_date: pd.Timestamp, today: pd.Timestamp) -> str:
    """"next ~Dec 9" (the year too when it isn't this one), or "was due ~Nov 9" once it's passed."""
    day = f"{next_date:%b} {next_date.day}" + (f", {next_date.year}" if next_date.year != today.year else "")
    return f"was due ~{day}" if next_date < today else f"next ~{day}"


def recurring_tile(row, today: pd.Timestamp, slots: dict[str, int]) -> str:
    change = analytics.price_change_cents(int(row["typical_cents"]), int(row["last_cents"]))
    change_text = f"{'↑' if change > 0 else '↓'} {fmt_money(abs(change))}" if change else ""
    slot = slots.get(row["category"])
    color = slot_style(slot)[0] if slot is not None else theme.current().other
    return theme.recurring_tile_html(
        row["merchant"],
        f"{fmt_money(int(row['typical_cents']))} {analytics.how_often(row['every_months']).lower()}",
        next_due_text(pd.Timestamp(row["next_date"]), today),
        f"{fmt_money(int(row['yearly_cents']))} / yr",
        color,
        price_change=change_text,
        due_soon=bool(row["due_soon"]),
    )


def recurring_section(recurring: pd.DataFrame, tx: pd.DataFrame, cats) -> None:
    """A summary line, then a tile per charge: due within the week first, then biggest yearly cost."""
    today = pd.Timestamp(tx["date"].max()).normalize()  # the latest data, so the demo's year reads right
    ordered = analytics.recurring_in_order(recurring, today)
    s = analytics.recurring_summary(ordered)
    st.markdown(
        theme.recurring_summary_html(
            f"{s.count} charge{'s' if s.count != 1 else ''} · {fmt_money(s.monthly_cents)} a month"
            f" · {fmt_money(s.yearly_cents)} a year"
        ),
        unsafe_allow_html=True,
    )
    slots = analytics.category_slots(cats, tx)
    tiles = [recurring_tile(row, today, slots) for _, row in ordered.iterrows()]
    st.markdown(theme.recurring_grid_html(tiles[:RECURRING_SHOWN]), unsafe_allow_html=True)
    if len(tiles) > RECURRING_SHOWN:
        with st.expander(f"Show {len(tiles) - RECURRING_SHOWN} more"):
            st.markdown(theme.recurring_grid_html(tiles[RECURRING_SHOWN:]), unsafe_allow_html=True)


st.title("Overview")

cats = load_categories()
with closing(db.connect()) as conn:  # the accounts the user hid are left out of the whole page
    problem = rules.ensure_applied_or_error(conn, cats)
    df = db.load_transactions(conn, include_hidden=False)
    saved_period = db.get_meta(conn, PERIOD_SETTING)
    accounts = db.list_accounts(conn, include_hidden=False)
    snapshots = balances.load_snapshots(conn, include_hidden=False)
    held = db.latest_holdings(conn, [a["id"] for a in accounts])
    before = db.latest_holdings(conn, [a["id"] for a in accounts], previous=True)
    # Except in working out the Portfolio's deposits: hiding a bank account doesn't change them.
    every_row, every_account = db.load_transactions(conn), db.list_accounts(conn)
    plaid_deposits, from_plaid = plaid_sync.load_deposits(conn), plaid_sync.deposits_from_plaid(conn)
    pending = plaid_sync.pending_cents(conn)
    try:
        rule_list = rules.load_rules(conn, cats)
    except ValueError:
        rule_list = []  # `problem` already names the broken rule
    waiting = pending_rows.load_pending(conn, rule_list, cats, include_hidden=False)
if problem:
    theme.callout(problem, "error")

# Each deposit goes to the account it's for, hidden ones too; then a hidden investment account's go with it.
flows = balances.deposits(every_row, classify_rows(every_row, cats), rules.investing_returns(rule_list, cats),
                          every_account, plaid_deposits, from_plaid)
hidden = {a["id"] for a in every_account} - {a["id"] for a in accounts}
flows = flows[~flows["account_id"].isin(hidden)]

if accounts:
    net_worth_figure(balances.net_worth(accounts, snapshots, df, pending), accounts)
# From here on, the pending rows count too (after net worth: its balances count them already).
df = pending_rows.with_pending(df, waiting)

if df.empty:
    theme.callout(EMPTY)
    st.page_link("app_pages/0_Accounts.py", label="Open Accounts", icon=":material/account_balance:")
    # No bank rows here, but an investment account's values (and Plaid's deposits) still make a Portfolio.
    if balances.portfolio(accounts, snapshots, flows, "All") is not None:
        st.header("Portfolio")
        portfolio_section(accounts, snapshots, flows, held, before)
    st.stop()

totals = month_totals(df, cats)
months = list(totals.index[::-1])
options = list(PERIODS)
pickers = st.container(horizontal=True, gap="small")  # Show, and Month beside it, as small dropdowns
period = pickers.selectbox(
    "Show",
    options,
    index=options.index(saved_period) if saved_period in PERIODS else 0,
    key="overview_period",
    width=160,
)
if period != saved_period:
    remember_period(period)

if period == "Month":
    end = pickers.selectbox("Month", months, format_func=month_label, key="overview_month", width=200)
else:
    end = months[0]  # periods end at your latest month
window = period_window(totals, PERIODS[period], end)
sums = period_sum(window)
active_months = months_with_data(totals, window)
if period != "Month":
    note = (
        f"; monthly averages use the {active_months} months with transactions"
        if active_months < len(window)
        else ""
    )
    st.caption(f"{span(list(window.index))}{note}.")

period_end = pd.Period(window.index[-1], freq="M").end_time.date()
tx = analytics.classified(df, cats)
window_months = list(window.index)
when = month_label(end) if period == "Month" else span(window_months)
period_start = (pd.Period(window.index[0], freq="M") - 1).end_time.date()
tiles = []
for label, key in TILES:
    average = f"{fmt_money(round(int(sums[key]) / active_months))} a month" if period != "Month" else None
    tiles.append((key, label, theme.kpi_tile(label, fmt_money(int(sums[key])), theme.current().series[key],
                                             note=average)))
    if key == "investing":
        tiles.append(("gains", "Investment gains",
                      investment_gains_tile(accounts, snapshots, flows, period_start, period_end)))
opened = tile_grid(tiles)
if opened == "gains":
    show_gains("Investment gains", accounts, snapshots, flows, period_start, period_end, when)
elif opened is not None:
    show_tile(opened, dict((k, l) for l, k in TILES)[opened], tx, cats, window_months, when)
in_window = int(waiting["date"].dt.strftime("%Y-%m").isin(list(window.index)).sum()) if not waiting.empty else 0
if in_window:
    st.caption(f"Includes {in_window} pending transaction{'s' if in_window != 1 else ''}, counted on the day "
               "Plaid saw them until the bank posts them.")

kpis = analytics.window_kpis(tx, cats, totals, window_months)
biggest_swatch = (
    slot_style(analytics.category_slots(cats, tx)[kpis.biggest_category])[0] if kpis.biggest_category else None
)
small_tiles(kpis, biggest_swatch)

st.header("Portfolio")
portfolio_section(accounts, snapshots, flows, held, before)

st.header("Breakdown")
breakdown_panel(tx, cats, window_months, when)

chart_window = list(last_n_months(totals, end, max(12, len(window))).index)  # recurring charges look back a year

st.header("Recurring charges")
recurring = analytics.recurring_charges(tx, chart_window, window_months)
if recurring.empty:
    theme.callout(
        "No recurring charges in this period. A charge counts once the same merchant bills you "
        "on a steady schedule, at about the same amount, in at least 3 months."
    )
else:
    recurring_section(recurring, tx, cats)

st.header("Top merchants")
top = analytics.top_merchants(tx, window_months)
if top.empty:
    theme.callout("No spending in this period.")
else:
    with st.expander(f"The {len(top)} merchants you spent most at", expanded=False):  # collapsed: the user's call
        st.dataframe(
            pd.DataFrame(
                {
                    "Merchant": top["merchant"],
                    "Category": top["category"],
                    "Transactions": top["transactions"],
                    "Total": [fmt_money(int(c)) for c in top["total_cents"]],
                    "Average": [fmt_money(int(c)) for c in top["average_cents"]],
                }
            ),
            hide_index=True,
            width="stretch",
            column_config=money_columns("Total", "Average"),
        )
