"""The sign-in screen app.py shows before anything else, when auth.required(), and the My account
dialog.

- No accounts yet: Create account. Otherwise Sign in, with a quiet Create account under it (anyone
  at the screen may make one, the user's call 2026-12-15: a new account can't open anyone else's
  data). The 2026-12-13 one-user login (data/login.json) signs in too, the once: it moves into an
  account (money/migrate.py).
- Signing in keeps the account, its data key included, in the browser session (server memory),
  and app.py hands it to money/db.py on every run. Sign out drops the whole session.
- In the portfolio site's look (its editor surface, borders and pink), with no heading: the
  fields, one button, a quiet link, and an error when there is one (the user's call). Create
  account adds one line: a forgotten password loses the data."""

from __future__ import annotations

import html
import time

import streamlit as st

from money import auth, db, migrate, theme
from money.theme import DARK_PALETTE as _p

ACCOUNT = "account"  # session state: the signed-in auth.Account
MODE = "login-mode"  # session state: "create" while Create account is open beside existing accounts
DIALOG = "account-dialog"  # session state: True while My account is open, so a full rerun keeps it

# Every rule below holds only while the screen's own elements are on the page. After Sign in,
# Streamlit keeps this CSS's element until the dashboard's whole run (the launch sync included) has
# finished, and unscoped it squeezed the dashboard into the login's column, sidebar hidden
# (2026-12-14). The keys are the two forms' buttons (_create, _sign_in); CSS nesting puts each rule
# under the scope.
SCOPE = "body:has(.st-key-login-submit, .st-key-login-set, .ns-login-error)"

CSS = f"""{SCOPE} {{
.stApp {{ background: {_p["surface"]}; }}
[data-testid="stHeader"], [data-testid="stToolbar"], [data-testid="stSidebar"],
[data-testid="stSidebarCollapsedControl"], [data-testid="InputInstructions"] {{ display: none; }}
[data-testid="stMainBlockContainer"], .block-container {{
  max-width: 420px; margin: 0 auto; padding: 24vh 20px 48px;
}}
.stApp, .stApp input, .stApp button {{ font-family: "IBM Plex Sans", "Segoe UI", system-ui, sans-serif; }}
.stApp label p {{ color: {_p["muted"]}; font-size: 0.85rem; }}
[data-testid="stTextInputRootElement"] {{
  background: {_p["bg"]}; border: 1px solid {_p["border"]}; border-radius: 6px;
}}
[data-testid="stTextInputRootElement"]:focus-within {{ border-color: {_p["pink"]}; }}
[data-testid="stTextInputField"] {{ background: {_p["bg"]}; color: {_p["text"]}; caret-color: {_p["pink"]}; }}
[data-testid="stTextInputRootElement"] button {{ background: transparent; color: {_p["muted"]}; }}
[data-testid="stFormSubmitButton"] button {{
  margin-top: 8px; background: {_p["pink"]}; border: 1px solid {_p["pink"]};
  color: {_p["bg"]}; font-weight: 500; border-radius: 6px;
}}
[data-testid="stFormSubmitButton"] button:hover {{ background: {_p["pinkDim"]}; border-color: {_p["pinkDim"]}; color: {_p["bg"]}; }}
[data-testid="stFormSubmitButton"] button p {{ color: {_p["bg"]}; }}
.st-key-login-switch {{ text-align: center; }}
.st-key-login-switch button p {{ color: {_p["muted"]}; font-size: 0.85rem; }}
.st-key-login-switch button:hover p {{ color: {_p["pink"]}; }}
.ns-login-error {{ color: {_p["pink"]}; font-size: 0.9rem; margin-top: 4px; }}
.ns-login-note {{ color: {_p["muted"]}; font-size: 0.8rem; margin-top: 4px; }}
}}
"""

FORGOTTEN = "A forgotten password can't be reset: the account's data is lost with it."


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _error(text: str) -> None:
    st.markdown(f'<div class="ns-login-error">{html.escape(text)}</div>', unsafe_allow_html=True)


def _signed_in(account: auth.Account) -> None:
    st.session_state[ACCOUNT] = account
    st.session_state.pop(MODE, None)
    st.rerun()


def _switch(label: str, mode: str | None) -> None:
    if st.button(label, key="login-switch", type="tertiary", width="stretch"):
        if mode:
            st.session_state[MODE] = mode
        else:
            st.session_state.pop(MODE, None)
        st.rerun()


def _create(can_go_back: bool) -> None:
    """Username and one password: no Confirm password (the user's call 2026-12-14)."""
    with st.form("create-login", border=False):
        user = st.text_input("Username", key="login-new-user", autocomplete="username")
        password = st.text_input("Password", type="password", key="login-new", autocomplete="new-password")
        submitted = st.form_submit_button("Create account", key="login-set", width="stretch")
    if submitted:
        try:
            account = auth.create_account(user, password)
        except ValueError as error:
            _error(str(error))
        else:
            _signed_in(account)
    st.markdown(f'<div class="ns-login-note">{html.escape(FORGOTTEN)}</div>', unsafe_allow_html=True)
    if can_go_back:
        _switch("Sign in instead", None)


def _sign_in() -> None:
    with st.form("sign-in", border=False):
        user = st.text_input("Username", key="login-user", autocomplete="username")
        password = st.text_input("Password", type="password", key="login-password",
                                 autocomplete="current-password")
        submitted = st.form_submit_button("Sign in", key="login-submit", width="stretch")
    if submitted:
        account = auth.sign_in(user, password)
        if account is None and auth.has_legacy() and auth.check_legacy(user, password):
            try:
                account = migrate.from_legacy(user, password)  # the 2026-12-13 login, moved in once
            except Exception as error:  # undone by from_legacy: the old login still works
                _error(f"Couldn't move your data into an account ({error}). Nothing was changed.")
                return
        if account is not None:
            _signed_in(account)
        _pause(1)  # each wrong try costs a second
        _error("Wrong username or password.")
    _switch("Create account", "create")


def gate() -> bool:
    """True when the app may run: no login needed, or signed in this session (the account is then
    db's for this run). Otherwise it draws the screen and returns False (app.py then stops)."""
    if not auth.required():
        return True
    account = st.session_state.get(ACCOUNT)
    if account is not None:
        db.use_account(account.id, account.key)
        return True
    st.html(f"<style>{CSS}</style>")
    try:
        has_accounts = auth.has_accounts()
    except auth.RegistryError:
        _error("The accounts file can't be read: data/accounts.json.")
        return False
    if not has_accounts and not auth.has_legacy():
        _create(can_go_back=False)
    elif st.session_state.get(MODE) == "create":
        _create(can_go_back=True)
    else:
        _sign_in()
    return False


def sign_out() -> None:
    """Forget the account and everything else this browser session held, then show Sign in."""
    for key in list(st.session_state.keys()):
        del st.session_state[key]
    db.use_account(None)
    st.rerun()


def _closed() -> None:
    st.session_state.pop(DIALOG, None)


RULES_HELP = ("Rules with names in them (landlord, roommates, family), as rules.local.yaml had them: "
              "rules: then one '- match: TEXT' and 'category: NAME' per rule.")


def _own_rules() -> None:
    """The account's own rules (account_settings.LOCAL_RULES), checked before they're saved; the
    pages apply them again on their next load (rules.ensure_applied sees they changed)."""
    from money import account_settings, rules
    from money.categories import load_categories

    current = account_settings.get(account_settings.LOCAL_RULES) or ""
    with st.form("own-rules", border=False):
        text = st.text_area("Your own rules", value=current, key="own-rules-text", height=180, help=RULES_HELP)
        submitted = st.form_submit_button("Save rules", key="own-rules-save")
    if submitted:
        try:
            rules.load_text_rules(text, "Your own rules", load_categories(), source="local")
        except ValueError as error:
            st.error(str(error))
        else:
            account_settings.put(account_settings.LOCAL_RULES, text if text.strip() else None)
            st.success("Rules saved.")


@st.dialog("My account", width="large", on_dismiss=_closed)
def _account_dialog(account: auth.Account) -> None:
    st.markdown(f"Signed in as **{html.escape(account.name)}**")
    if st.button("Sign out", key="sign-out", icon=":material/logout:"):
        sign_out()
    st.divider()
    with st.form("change-password", border=False):
        old = st.text_input("Current password", type="password", key="password-old", autocomplete="current-password")
        new = st.text_input("New password", type="password", key="password-new", autocomplete="new-password")
        submitted = st.form_submit_button("Change password", key="password-change")
    if submitted:
        try:
            auth.change_password(account.name, old, new)
        except ValueError as error:
            st.error(str(error))
        else:
            st.success("Password changed.")
    st.divider()
    _own_rules()


def account_button() -> None:
    """My account, at the sidebar's bottom left above the theme toggle. Signed in, it opens the
    dialog; without a login (the demos, a MONEY_DB) it stays the faded placeholder (the user's call
    2026-12-14)."""
    account = st.session_state.get(ACCOUNT) if auth.required() else None
    if st.sidebar.button("My account", key=theme.ACCOUNT_KEY, icon=":material/account_circle:",
                         disabled=account is None):
        st.session_state[DIALOG] = True
    if account is not None and st.session_state.get(DIALOG):
        _account_dialog(account)
