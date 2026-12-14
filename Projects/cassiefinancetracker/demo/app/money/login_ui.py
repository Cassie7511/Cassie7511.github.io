"""The login screen app.py shows before anything else, when auth.required(): Create login on the
first run (no data/login.json), then Sign in. Signing in lasts for the browser session. In the
portfolio site's look (its editor surface, borders and pink), with no heading: nothing written but
the fields, one button and an error when there is one (the user's call)."""

from __future__ import annotations

import html
import time

import streamlit as st

from money import auth
from money.theme import DARK_PALETTE as _p

SIGNED_IN = "signed_in"  # session state: True once signed in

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
.ns-login-error {{ color: {_p["pink"]}; font-size: 0.9rem; margin-top: 4px; }}
}}
"""


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _error(text: str) -> None:
    st.markdown(f'<div class="ns-login-error">{html.escape(text)}</div>', unsafe_allow_html=True)


def _signed_in() -> None:
    st.session_state[SIGNED_IN] = True
    st.rerun()


def _create() -> None:
    """Username and one password: no Confirm password (the user's call 2026-12-14)."""
    with st.form("create-login", border=False):
        user = st.text_input("Username", key="login-new-user", autocomplete="username")
        password = st.text_input("Password", type="password", key="login-new", autocomplete="new-password")
        submitted = st.form_submit_button("Create login", key="login-set", width="stretch")
    if not submitted:
        return
    try:
        auth.set_login(user, password)
    except ValueError as error:
        _error(str(error))
        return
    _signed_in()


def _sign_in() -> None:
    with st.form("sign-in", border=False):
        user = st.text_input("Username", key="login-user", autocomplete="username")
        password = st.text_input("Password", type="password", key="login-password",
                                 autocomplete="current-password")
        submitted = st.form_submit_button("Sign in", key="login-submit", width="stretch")
    if not submitted:
        return
    if auth.check_login(user, password):
        _signed_in()
    _pause(1)  # each wrong try costs a second
    _error("Wrong username or password.")


def gate() -> bool:
    """True when the app may run: no login needed, or signed in this session. Otherwise it draws
    the login screen and returns False (app.py then stops)."""
    if not auth.required() or st.session_state.get(SIGNED_IN):
        return True
    st.html(f"<style>{CSS}</style>")
    if not auth.has_login():
        _create()
        return False
    try:
        auth.check_file()
    except auth.PasswordFileError:
        _error("The login file can't be read. Delete data/login.json to create a new login.")
        return False
    _sign_in()
    return False
