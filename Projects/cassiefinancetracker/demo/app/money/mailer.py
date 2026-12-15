"""Email from the app: today only Forgot password?'s reset link (money/login_ui.py). Nobody is
signed in when a reset is asked for, so the mail account it sends from is set in .env (or the file
MONEY_ENV names), not in an account:

    SMTP_HOST=smtp.gmail.com
    SMTP_PORT=587                  # 587 STARTTLS (the default), 465 TLS from the start
    SMTP_USER=you@gmail.com
    SMTP_PASSWORD=<an app password>
    SMTP_FROM=you@gmail.com        # optional: SMTP_USER

Without SMTP_HOST, configured() is False and Forgot password? says resets aren't set up. A host on
this PC (localhost, a debug server) with no SMTP_USER is sent to without TLS or a login. Nothing is
ever logged: the password is a secret, and the message holds a reset link. Tests swap _connect.
smtplib and ssl are imported only when sending, so the web demo never loads them."""

from __future__ import annotations

from dataclasses import dataclass, field
from email.message import EmailMessage

from dotenv import dotenv_values

from money import plaid_client

TIMEOUT = 10
SUBJECT = "Reset your FinanceTracker password"


@dataclass(frozen=True)
class MailSettings:
    host: str
    port: int
    user: str
    password: str = field(repr=False)
    sender: str


def settings() -> MailSettings | None:
    values = dotenv_values(plaid_client.env_file(), encoding="utf-8")
    host = (values.get("SMTP_HOST") or "").strip()
    if not host:
        return None
    user = (values.get("SMTP_USER") or "").strip()
    try:
        port = int((values.get("SMTP_PORT") or "587").strip())
    except ValueError:
        return None
    sender = (values.get("SMTP_FROM") or "").strip() or user or "financetracker@localhost"
    return MailSettings(host, port, user, (values.get("SMTP_PASSWORD") or "").strip(), sender)


def configured() -> bool:
    return settings() is not None


def _connect(s: MailSettings):
    """An SMTP connection, secured unless it's a debug server on this PC. smtplib and ssl are
    imported here: the web demo's browser Python may have no ssl, and it never sends mail."""
    import smtplib
    import ssl

    local = s.host in ("localhost", "127.0.0.1", "::1") and not s.user
    if s.port == 465 and not local:
        return smtplib.SMTP_SSL(s.host, s.port, timeout=TIMEOUT, context=ssl.create_default_context())
    smtp = smtplib.SMTP(s.host, s.port, timeout=TIMEOUT)
    if not local:
        smtp.starttls(context=ssl.create_default_context())
    return smtp


def send(to: str, subject: str, body: str) -> None:
    """Send a plain-text email. Raises RuntimeError when mail isn't set up, and OSError /
    smtplib.SMTPException when it can't be sent."""
    s = settings()
    if s is None:
        raise RuntimeError("Email isn't set up on this PC.")
    message = EmailMessage()
    message["From"], message["To"], message["Subject"] = s.sender, to, subject
    message.set_content(body)
    with _connect(s) as smtp:
        if s.user:
            smtp.login(s.user, s.password)
        smtp.send_message(message)


def reset_body(link: str, minutes: int) -> str:
    return (
        "Someone asked to reset the password of your FinanceTracker account.\n\n"
        f"To choose a new one, open this link on the computer FinanceTracker runs on, within {minutes} minutes:\n\n"
        f"{link}\n\n"
        "Your data stays as it is. If you didn't ask for this, ignore this email: your password hasn't changed.\n"
    )
