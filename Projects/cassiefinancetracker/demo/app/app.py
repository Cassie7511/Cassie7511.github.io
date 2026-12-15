"""Money dashboard. Run with money.cmd, or: python -m money.serve app.py (streamlit run app.py works too,
with a white flash on load)."""

from contextlib import closing
from pathlib import Path

import streamlit as st

from money import db, login_ui, migrate, plaid_demo, plaid_ui, theme, workspace

ICON = Path(__file__).parent / "assets" / "icon.png"  # the Night Sakura keycap with 夜 (night)

# On a wide window theme.CSS makes the sidebar an icon rail that opens on hover, whatever state
# Streamlit gives it, and hides its collapse and expand buttons. "auto" keeps Streamlit's own sidebar
# closed on a narrow window, rather than opening it over the page on every load.
st.set_page_config(page_title="FinanceTracker", page_icon=str(ICON), layout="wide", initial_sidebar_state="auto")
# The CSS first of all, so no page ever draws without it: Streamlit's own wide sidebar showed for a
# moment before the icon rail otherwise.
theme.early_css()
# The login (money/login_ui.py) before anything opens a database or syncs: off in the demo. Signed
# in, it makes the account's encrypted files this run's (db.use_account).
if not login_ui.gate():
    st.stop()
# Which of data/'s databases this run uses (My real banks or Practice), before anything opens one.
# None with MONEY_DB set: that file is the database.
current_workspace = workspace.activate()

# The page the app opens on: Accounts while this workspace's database has no accounts (a new user
# starts by connecting a bank there), else the Overview. Decided on a browser session's first run
# and kept, so the rerun after connecting a bank doesn't move the page.
if "default_page" not in st.session_state:
    with closing(db.connect()) as conn:
        st.session_state["default_page"] = "overview" if db.list_accounts(conn) else "accounts"
first_page = st.session_state["default_page"]

# Every page has an icon: the resting sidebar shows nothing else.
pages = {
    "Dashboard": [
        st.Page("app_pages/1_Overview.py", title="Overview", icon=":material/dashboard:",
                default=first_page == "overview"),
        st.Page("app_pages/2_Transactions.py", title="Transactions", icon=":material/receipt_long:"),
    ],
    "Data": [st.Page("app_pages/0_Accounts.py", title="Accounts", icon=":material/account_balance:",
                     default=first_page == "accounts")],
}
page = st.navigation(pages)  # draws the sidebar, so it's there while Plaid syncs
# Before the sync: the look picked with the light/dark toggle it adds at the sidebar's bottom left
# (stored in the database); a change of look reruns at once, and early_css draws the new one.
with closing(db.connect()) as conn:
    theme.apply_theme(conn)
# Above the theme toggle on every version, the demos too (the user's call 2026-12-14): signed in, it
# opens My account (Sign out, Change password); in the demos it's a faded placeholder.
login_ui.account_button()
if backup := migrate.backup_left():  # the account's unencrypted copy from before accounts
    st.markdown(theme.backup_banner_html(backup), unsafe_allow_html=True)
if plaid_demo.running():  # money demo: Demo Data above everything else on every page
    st.markdown(theme.mode_banner_html("demo"), unsafe_allow_html=True)
elif current_workspace == "practice":  # the same place in the Practice workspace: Plaid's test bank
    st.markdown(theme.mode_banner_html("practice"), unsafe_allow_html=True)
plaid_ui.launch_sync()  # once per browser session; its notes sit above the page
page.run()
