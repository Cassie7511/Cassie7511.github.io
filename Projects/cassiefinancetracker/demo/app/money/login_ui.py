"""The sign-in screens app.py shows before anything else, when auth.required(), and the My account
dialog. Accounts are by email (money/auth.py; the user's call 2026-12-15).

- No accounts yet: Create account, which makes this PC's admin. Otherwise Sign in, with quiet
  Create account (anyone at the screen may make one) and Forgot password? under it.
- Forgot password? emails a reset link (money/mailer.py) to localhost/?reset=<token>; that link opens
  New password, which keeps the account's data (auth.use_reset) and signs it in.
- A username account from before emails signs in with its username once, then Add your email.
- Signing in keeps the account, its data key included, in the browser session (server memory),
  and app.py hands it to money/db.py on every run. Sign out drops the whole session.
- In the portfolio site's look (its editor surface, borders and pink), with no heading: the
  fields, one button, quiet links, and an error or one line of note where needed (the user's
  call)."""

from __future__ import annotations

import html
import time
from urllib.parse import urlsplit

import streamlit as st

from money import auth, db, mailer, theme
from money.theme import DARK_PALETTE as _p

ACCOUNT = "account"  # session state: the signed-in auth.Account
MODE = "login-mode"  # session state: "create" or "forgot" while that screen is open beside Sign in
DIALOG = "account-dialog"  # session state: True while My account is open, so a full rerun keeps it

# Every rule below holds only while the screen's own elements are on the page. After Sign in,
# Streamlit keeps this CSS's element until the dashboard's whole run (the launch sync included) has
# finished, and unscoped it squeezed the dashboard into the login's column, sidebar hidden
# (2026-12-14). The keys are the screens' buttons; CSS nesting puts each rule under the scope.
SCOPE = ("body:has(.st-key-login-submit, .st-key-login-set, .st-key-login-reset-send, .st-key-login-reset-set,"
         " .st-key-login-add-email, .ns-login-error)")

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
.st-key-login-switch, .st-key-login-forgot {{ text-align: center; }}
.st-key-login-switch button p, .st-key-login-forgot button p {{ color: {_p["muted"]}; font-size: 0.85rem; }}
.st-key-login-switch button:hover p, .st-key-login-forgot button:hover p {{ color: {_p["pink"]}; }}
.ns-login-error {{ color: {_p["pink"]}; font-size: 0.9rem; margin-top: 4px; }}
.ns-login-note {{ color: {_p["muted"]}; font-size: 0.8rem; margin-top: 4px; }}
}}
"""

FIRST_NOTE = "You're this PC's admin: you'll see which emails have accounts here."
OTHERS_NOTE = "This PC's admin can see your email, not your data."
SENT = "If that email has an account, a reset link is on its way."
NO_RESETS = "Reset by email isn't set up on this PC."
ADD_EMAIL_NOTE = "Sign-in is by email now: add yours. Your password stays the same."
RESET = "reset"  # the query parameter a reset link carries
DEFAULT_ORIGIN = "http://localhost:8501"


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _error(text: str) -> None:
    st.markdown(f'<div class="ns-login-error">{html.escape(text)}</div>', unsafe_allow_html=True)


def _note(text: str) -> None:
    st.markdown(f'<div class="ns-login-note">{html.escape(text)}</div>', unsafe_allow_html=True)


def _signed_in(account: auth.Account) -> None:
    st.session_state[ACCOUNT] = account
    st.session_state.pop(MODE, None)
    st.rerun()


def _switch(label: str, mode: str | None, key: str = "login-switch") -> None:
    if st.button(label, key=key, type="tertiary", width="stretch"):
        if mode:
            st.session_state[MODE] = mode
        else:
            st.session_state.pop(MODE, None)
        st.rerun()


def _create(first: bool) -> None:
    """Email and one password: no Confirm password (the user's call 2026-12-14)."""
    with st.form("create-login", border=False):
        email = st.text_input("Email", key="login-new-user", autocomplete="email")
        password = st.text_input("Password", type="password", key="login-new", autocomplete="new-password")
        submitted = st.form_submit_button("Create account", key="login-set", width="stretch")
    if submitted:
        try:
            account = auth.create_account(email, password)
        except ValueError as error:
            _error(str(error))
        else:
            _signed_in(account)
    _note(FIRST_NOTE if first else OTHERS_NOTE)
    if not first:
        _switch("Sign in instead", None)


def _sign_in() -> None:
    with st.form("sign-in", border=False):
        email = st.text_input("Email", key="login-user", autocomplete="email")
        password = st.text_input("Password", type="password", key="login-password",
                                 autocomplete="current-password")
        submitted = st.form_submit_button("Sign in", key="login-submit", width="stretch")
    if submitted:
        account = auth.sign_in(email, password)
        if account is not None:
            _signed_in(account)
        _pause(1)  # each wrong try costs a second
        _error("Wrong email or password.")
    _switch("Create account", "create")
    _switch("Forgot password?", "forgot", key="login-forgot")


LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")


def _origin() -> str:
    """Where this app is open, for the reset link: the browser's address only when it's this PC
    (any port), else DEFAULT_ORIGIN. The address comes from the request's Host header, which the
    asker controls, so a link is never built on another host (password-reset poisoning)."""
    try:
        parts = urlsplit(st.context.url or "")
        host, port = parts.hostname, parts.port
    except Exception:  # no browser context (AppTest), or a malformed address
        return DEFAULT_ORIGIN
    if parts.scheme not in ("http", "https") or host not in LOCAL_HOSTS:
        return DEFAULT_ORIGIN
    shown = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{shown}" + (f":{port}" if port else "")


def _forgot() -> None:
    """Forgot password?: always the same answer, so the screen never tells whether an email has an
    account. Only a failure to send says more (the address had one): this runs on the owner's PC."""
    if not (mailer.configured() and auth.resets_available()):
        _error(NO_RESETS)
        _switch("Back to sign in", None)
        return
    with st.form("forgot", border=False):
        email = st.text_input("Email", key="login-reset-email", autocomplete="email")
        submitted = st.form_submit_button("Send reset link", key="login-reset-send", width="stretch")
    if submitted:
        token = auth.request_reset(email)
        if token:
            link = f"{_origin()}/?{RESET}={token}"
            try:
                mailer.send(auth.normalize_email(email), mailer.SUBJECT, mailer.reset_body(link, auth.RESET_MINUTES))
            except Exception:  # never shown: the error could hold mail settings
                _error("Couldn't send the email. Check the SMTP settings in .env.")
                _switch("Back to sign in", None)
                return
        _note(SENT)
    _switch("Back to sign in", None)


def _new_password(token: str) -> None:
    """The page a reset link opens: a new password, then signed in with the data kept."""
    with st.form("new-password", border=False):
        password = st.text_input("New password", type="password", key="login-reset-new", autocomplete="new-password")
        submitted = st.form_submit_button("Set new password", key="login-reset-set", width="stretch")
    if submitted:
        try:
            account = auth.use_reset(token, password)
        except ValueError as error:
            _error(str(error))
        else:
            st.query_params.clear()
            _signed_in(account)
    if st.button("Back to sign in", key="login-switch", type="tertiary", width="stretch"):
        st.query_params.clear()
        st.rerun()


def _add_email(account: auth.Account) -> None:
    """Once, for a username account from before emails."""
    with st.form("add-email", border=False):
        email = st.text_input("Email", key="login-add-email-field", autocomplete="email")
        submitted = st.form_submit_button("Save email", key="login-add-email", width="stretch")
    if submitted:
        try:
            moved = auth.add_email(account, email)
        except ValueError as error:
            _error(str(error))
        else:
            _signed_in(moved)
    _note(ADD_EMAIL_NOTE)


def gate() -> bool:
    """True when the app may run: no login needed, or signed in this session (the account is then
    db's for this run). Otherwise it draws a screen and returns False (app.py then stops)."""
    if not auth.required():
        return True
    account = st.session_state.get(ACCOUNT)
    token = st.query_params.get(RESET)
    if account is not None and not account.needs_email:
        if token:  # a reset link opened while signed in: nothing to do
            st.query_params.clear()
        db.use_account(account.id, account.key)
        return True
    st.html(f"<style>{CSS}</style>")
    if account is not None:
        _add_email(account)
        return False
    if token:
        _new_password(token)
        return False
    try:
        has_accounts = auth.has_accounts()
    except auth.RegistryError:
        _error("The accounts file can't be read: data/accounts.json.")
        return False
    mode = st.session_state.get(MODE)
    if not has_accounts:
        _create(first=True)
    elif mode == "create":
        _create(first=False)
    elif mode == "forgot":
        _forgot()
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
    # A dialog's buttons rerun only the dialog (a fragment), without gate(): the account is set
    # here too, or Save rules finds none (seen in the browser 2026-12-15; AppTest reruns it all).
    db.use_account(account.id, account.key)
    st.markdown(f"Signed in as <b>{html.escape(account.name)}</b>", unsafe_allow_html=True)
    if st.button("Sign out", key="sign-out", icon=":material/logout:"):
        sign_out()
    st.divider()
    with st.form("change-password", border=False):
        old = st.text_input("Current password", type="password", key="password-old", autocomplete="current-password")
        new = st.text_input("New password", type="password", key="password-new", autocomplete="new-password")
        submitted = st.form_submit_button("Change password", key="password-change")
    if submitted:
        try:
            auth.change_password(account, old, new)
        except ValueError as error:
            st.error(str(error))
        else:
            st.success("Password changed.")
    st.divider()
    _own_rules()
    if account.admin:
        st.divider()
        _admin_accounts(account)


DELETING = "admin-deleting"  # session state: the account id whose Delete is waiting for Yes


def _admin_accounts(account: auth.Account) -> None:
    """The admin's list: who has an account on this PC, and Delete (two steps). Never their data."""
    st.markdown("**Accounts on this PC**")
    for listed in auth.admin_list(account):
        when = f" · since {listed.created}" if listed.created else ""
        pending = " · reset link sent" if listed.reset_pending else ""
        you = " (you, admin)" if listed.admin else ""
        left, right = st.columns([5, 1], vertical_alignment="center")
        left.markdown(f"<span>{html.escape(listed.email)}</span>{you}<span style='opacity:0.6'>{when}{pending}</span>",
                      unsafe_allow_html=True)
        if listed.admin:
            continue
        if st.session_state.get(DELETING) == listed.id:
            left.caption("Delete this account and all its data for good? Its Plaid connections stay at Plaid.")
            if right.button("Yes, delete", key=f"admin-delete-yes-{listed.id}"):
                auth.admin_delete(account, listed.id)
                st.session_state.pop(DELETING, None)
                st.rerun()
        elif right.button("Delete", key=f"admin-delete-{listed.id}", type="tertiary"):
            st.session_state[DELETING] = listed.id
            st.rerun()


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
