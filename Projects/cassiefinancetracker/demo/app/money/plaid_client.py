"""Plaid: the keys in .env and a small wrapper over the plaid-python SDK.

Everything else talks to Plaid through the `Plaid` interface, which returns plain dicts (the SDK's
`.to_dict()`: dates as `datetime.date`, enums as strings) and raises `PlaidError`, so the tests can
swap in `tests.plaid_fakes.FakePlaid` and never touch the network.

- Keys: `PLAID_CLIENT_ID`, `PLAID_SECRET_SANDBOX`, `PLAID_SECRET_PRODUCTION` and `PLAID_ENV`
  (sandbox, the default, or production) in `.env`, or the file `MONEY_ENV` names. The tests and
  `money demo` point `MONEY_ENV` at a file that doesn't exist, so they never see real keys.
  `key_status()` says which of them are filled in, without their values, and `save_keys()` writes
  the ones the Accounts page's form was given.
- Which environment: in workspace mode (no `MONEY_DB`; see money/db.py) the workspace picks it:
  Practice talks to Sandbox and Real to Production (`WORKSPACE_ENV`), whatever `PLAID_ENV` says.
  With `MONEY_DB` set (tests, the demo, the Sandbox check, scratch DBs), `PLAID_ENV` picks, as it
  always has.
- The Plaid CLI's `plaid keys write --env sandbox` writes `PLAID_SECRET` and `PLAID_ENV=sandbox`.
  In workspace mode, `PLAID_SECRET` stands in for a missing `PLAID_SECRET_<ENV>` when `PLAID_ENV`
  names that environment.
- With `MONEY_DEMO` set (`money demo`), `client()` never reads `.env`: it hands out the demo's
  offline stand-in (money/plaid_demo.py) on a demo database, and nothing on any other.
- Secrets and access tokens never reach a message or a log: `Settings` leaves the secret out of
  its repr, a `PlaidError` carries only Plaid's own error text or a fixed sentence, and the SDK's
  loggers (which log whole response bodies at DEBUG) stay at WARNING.
- Every request gives up after 20 seconds: a 20-second timeout and no retries. The one exception
  is /investments/transactions/get, at 120 seconds: Plaid says its first call on an Item whose Link
  included investments can block for 1-2 minutes.
- TLS checks Plaid's certificate against certifi's CA bundle, the same on every PC. The SDK's
  default is the system's store, and python.org's Python on a Mac has none until its Install
  Certificates.command is run: every call would fail as NETWORK.
- The SDK (`plaid`, with `urllib3` and `certifi`) is imported only inside `PlaidClient` and
  `_api_error`, never when this module loads. The web demo (tools/build_web_demo.py) runs in a
  browser with no SDK at all, and a test makes sure it doesn't need one.
"""

from __future__ import annotations

import contextlib
import errno
import io
import json
import logging
import os
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal, Protocol

from dotenv import dotenv_values
from dotenv.parser import parse_stream  # what dotenv.set_key reads a .env with

from money import account_settings, db

Env = Literal["sandbox", "production", "demo"]  # demo: money/plaid_demo.py, never a PLAID_ENV
ENVS = ("sandbox", "production")  # what PLAID_ENV may say; PlaidClient picks each one's plaid.Environment host
WORKSPACE_ENV: dict[str, str] = {"practice": "sandbox", "real": "production"}  # workspace mode only
TIMEOUT = 20  # seconds, for every request but one
INVESTMENTS_TRANSACTIONS_TIMEOUT = 120  # seconds: the first call can block for 1-2 minutes (Plaid)
CLIENT_NAME = "Cassie's FinanceTracker"  # what Plaid's login page calls the app
USER_ID = "local-user"  # Link's client_user_id without an account (MONEY_DB: tests, scratch DBs)


def user_id() -> str:
    """Link's client_user_id: the signed-in account's folder id (stable, and names no one), else USER_ID."""
    return db.current_account() or USER_ID

DAYS_REQUESTED = 730  # two years of history; Plaid only takes this when a bank is first connected
NETWORK_MESSAGE = "Couldn't reach Plaid."
UNEXPECTED_MESSAGE = "Plaid sent an answer the app couldn't read."


class PlaidError(Exception):
    """A Plaid call that failed. `code` is Plaid's `error_code` (e.g. ITEM_LOGIN_REQUIRED); NETWORK
    when Plaid couldn't be reached in time; HTTP_<status> (e.g. HTTP_502) for an error response
    without Plaid's error_code; or UNEXPECTED_RESPONSE when the SDK couldn't read the answer (a
    proxy's web page, say). `error_type` is Plaid's `error_type` when its answer had one (a rate
    limit is RATE_LIMIT_EXCEEDED, whatever its code), else None. The message is safe to show:
    Plaid's own text or a fixed sentence, never a request, token or secret."""

    def __init__(self, code: str, message: str | None = None, *, error_type: str | None = None):
        super().__init__(message or code)
        self.code = code
        self.error_type = error_type


@dataclass(frozen=True)
class Settings:
    client_id: str
    secret: str = field(repr=False)
    env: Env


def env_file() -> Path:
    """MONEY_ENV if set (tests, the demo), else the project's .env."""
    override = os.environ.get("MONEY_ENV")
    return Path(override) if override else db.PROJECT_ROOT / ".env"


@dataclass(frozen=True)
class KeyStatus:
    """Which Plaid keys are filled in: True or False for each, never the keys themselves."""

    client_id: bool
    sandbox: bool
    production: bool


def _read_keys() -> dict[str, str | None]:
    """The keys' lines: the signed-in account's (account_settings, written like a .env file), else
    env_file()'s."""
    if account_settings.active():
        return dotenv_values(stream=io.StringIO(account_settings.get(account_settings.PLAID_KEYS) or ""))
    return dotenv_values(env_file(), encoding="utf-8")


def _value(values: dict[str, str | None], name: str) -> str:
    return (values.get(name) or "").strip()


def _plaid_env(values: dict[str, str | None]) -> str:
    """What PLAID_ENV says, sandbox when it's missing or empty. It isn't checked here."""
    return (values.get("PLAID_ENV") or "sandbox").strip().lower()


def _secret(values: dict[str, str | None], env: str) -> str:
    """PLAID_SECRET_<ENV>, or else PLAID_SECRET when PLAID_ENV names `env`: the Plaid CLI writes
    that pair. Empty when neither is there."""
    secret = _value(values, f"PLAID_SECRET_{env.upper()}")
    if not secret and _plaid_env(values) == env:
        secret = _value(values, "PLAID_SECRET")
    return secret


def load_settings(env: str | None = None) -> Settings | None:
    """The Plaid keys from env_file(), or None until they're filled in. Reads the file without
    touching os.environ.

    With no `env` (MONEY_DB mode) it works as it always has: PLAID_ENV picks the environment,
    raising ValueError when it's neither sandbox nor production, and the secret is
    PLAID_SECRET_<ENV>. With `env` given (a workspace's), PLAID_ENV is never checked; it only
    decides whether PLAID_SECRET counts (_secret). Signed in to an account, its own keys."""
    values = _read_keys()
    if env is None:
        env = _plaid_env(values)
        if env not in ENVS:
            raise ValueError("PLAID_ENV must be sandbox or production")
        secret = _value(values, f"PLAID_SECRET_{env.upper()}")
    else:
        secret = _secret(values, env)
    client_id = _value(values, "PLAID_CLIENT_ID")
    if not client_id or not secret:
        return None
    return Settings(client_id, secret, env)


def key_status() -> KeyStatus:
    """Which keys env_file() holds, by the lookup load_settings(env) uses for each environment
    (PLAID_SECRET included). A bad PLAID_ENV is no error here."""
    values = _read_keys()
    return KeyStatus(
        client_id=bool(_value(values, "PLAID_CLIENT_ID")),
        sandbox=bool(_secret(values, "sandbox")),
        production=bool(_secret(values, "production")),
    )


def save_keys(client_id: str = "", sandbox: str = "", production: str = "") -> None:
    """The Accounts page's keys form: write PLAID_CLIENT_ID, PLAID_SECRET_SANDBOX and
    PLAID_SECRET_PRODUCTION into the signed-in account's settings, or without one into env_file(), making the file (and its folder) when it's missing.
    Each value is stripped, and an empty one is skipped, so the value already there stays. The
    file's other lines (ANTHROPIC_API_KEY, comments) are kept. Nothing is logged or returned: the
    values are secrets.

    All or nothing: the keys go in with one write of the whole file, to a temporary file beside it
    that then takes its place (readable by its owner only, 0600, off Windows). A read-only file
    raises PermissionError before anything is written; any other failure raises its OSError and
    leaves the file as it was. Neither message holds a key, only the file's name."""
    keys = {name: value.strip() for name, value in
            (("PLAID_CLIENT_ID", client_id), ("PLAID_SECRET_SANDBOX", sandbox),
             ("PLAID_SECRET_PRODUCTION", production)) if value.strip()}
    if not keys:
        return
    if account_settings.active():  # the signed-in account's own keys, in its encrypted settings.db
        text = account_settings.get(account_settings.PLAID_KEYS) or ""
        account_settings.put(account_settings.PLAID_KEYS, _with_keys(text, keys))
        return
    path = env_file()
    if path.exists() and not os.access(path, os.W_OK):
        raise PermissionError(errno.EACCES, "The keys file is read-only", str(path))
    text = path.read_text(encoding="utf-8") if path.exists() else ""
    path.parent.mkdir(parents=True, exist_ok=True)
    _replace_file(path, _with_keys(text, keys))


def _with_keys(text: str, keys: dict[str, str]) -> str:
    """A .env file's `text` with `keys` set, much as dotenv.set_key sets each: a line that sets one
    is replaced where it is, the rest are added at the end, and every other line (blank ones too)
    stays as it was. Values are single-quoted, with \\ and ' escaped, which dotenv reads back."""
    lines = {name: "{}='{}'\n".format(name, value.replace("\\", "\\\\").replace("'", "\\'"))
             for name, value in keys.items()}
    out: list[str] = []
    replaced: set[str] = set()
    for binding in parse_stream(io.StringIO(text)):
        original = binding.original.string
        if binding.key in lines:
            blank = original[: len(original) - len(original.lstrip())]  # blank lines the parser put before it
            out.append(blank + lines[binding.key])
            replaced.add(binding.key)
        else:
            out.append(original)
    added = [line for name, line in lines.items() if name not in replaced]
    if added and out and not out[-1].endswith("\n"):
        out.append("\n")
    return "".join(out + added)


TEMP_PREFIX = ".tmp_"  # the temporary file beside .env while it's written; .gitignore covers .tmp_*


def _replace_file(path: Path, text: str) -> None:
    """Put `text` in place of the file at `path` in one step (os.replace), so it's never half
    written. The temporary file is removed if that fails; if even that fails, it's named like
    .gitignore's .tmp_*, so it can't be committed."""
    handle, temp = tempfile.mkstemp(prefix=TEMP_PREFIX, dir=path.parent)
    replaced = False
    try:
        with open(handle, "w", encoding="utf-8") as file:
            file.write(text)
        if os.name != "nt":
            os.chmod(temp, 0o600)  # owner only: mkstemp's mode already, said here on purpose
        os.replace(temp, path)
        replaced = True
    finally:
        if not replaced:
            with contextlib.suppress(OSError):
                os.unlink(temp)


class Plaid(Protocol):
    """What the app asks of Plaid. Each method returns the response as a plain dict (except
    sandbox_public_token, which returns the token) and raises PlaidError. `env` is the environment
    it talks to: the Accounts page won't connect Sandbox's made-up banks into the real database,
    and doesn't offer connecting at all in the demo ("demo")."""

    env: Env

    def create_link_token(self, products: list[str], access_token: str | None = None) -> dict:
        """A Hosted Link session: {"link_token", "hosted_link_url", ...}. With an access token
        it's update mode (log in again to an existing Item), and products are ignored."""
        ...

    def get_link_token(self, link_token: str) -> dict: ...

    def exchange_public_token(self, public_token: str) -> dict:
        """{"access_token", "item_id", ...}"""
        ...

    def get_accounts(self, access_token: str) -> dict:
        """{"accounts": [...], ...}"""
        ...

    def transactions_sync(self, access_token: str, cursor: str | None, count: int = 500) -> dict:
        """One page of changes since `cursor` (None: from the start), with original descriptions
        and personal_finance_category v2 (money/plaid_categories.py maps that version)."""
        ...

    def investments_holdings(self, access_token: str) -> dict: ...

    def investments_transactions(self, access_token: str, start: date, end: date, offset: int = 0,
                                 count: int = 500, async_update: bool = False) -> dict:
        """One page of /investments/transactions/get for the days start..end (both required):
        {"investment_transactions": [...], "total_investment_transactions", ...}, newest first.
        Page by moving `offset` on by `count` (at most 500) until it reaches the total; history goes
        back 24 months. Each `amount` has Plaid's sign: positive is cash out of the account,
        negative cash in. `type` and `subtype` are plain strings ("cash", "deposit"). `async_update`
        is for an Item whose investments weren't set up at Link: Plaid then fetches the history in
        the background, answering PRODUCT_NOT_READY until it's in."""
        ...

    def sandbox_public_token(self, institution_id: str, products: list[str]) -> str:
        """A public token for a Sandbox Item, made without going through Link."""
        ...

    def remove_item(self, access_token: str) -> dict:
        """/item/remove: the Item is closed at Plaid for good, and its access token stops working.
        One already gone raises PlaidError("ITEM_NOT_FOUND")."""
        ...


class PlaidClient(Plaid):
    """The real Plaid, through the SDK, in the environment the settings name."""

    def __init__(self, settings: Settings):
        import certifi
        import plaid
        from plaid.api import plaid_api

        host = {"sandbox": plaid.Environment.Sandbox, "production": plaid.Environment.Production}[settings.env]
        configuration = plaid.Configuration(
            host=host,
            api_key={"clientId": settings.client_id, "secret": settings.secret},
            ssl_ca_cert=certifi.where(),  # not the system's store, which a Mac's python.org Python leaves empty
        )
        configuration.retries = 0  # urllib3 would retry a failed connection 3 times, 20 s each
        _quiet(logging.getLogger("plaid"))
        self.env: Env = settings.env
        self._api = plaid_api.PlaidApi(plaid.ApiClient(configuration))

    @staticmethod
    def _call(request: Callable[[], Any]) -> dict:
        """Run one SDK call and return its response as a dict; any failure becomes a PlaidError.
        `from None` keeps the SDK's exception (which can quote the HTTP exchange) out of tracebacks."""
        import plaid
        import urllib3

        try:
            return request().to_dict()
        except plaid.ApiException as error:
            raise _api_error(error) from None
        except plaid.OpenApiException:  # the SDK's other errors: an answer its models can't read
            raise PlaidError("UNEXPECTED_RESPONSE", UNEXPECTED_MESSAGE) from None
        except (urllib3.exceptions.HTTPError, OSError):  # connection failures and timeouts
            raise PlaidError("NETWORK", NETWORK_MESSAGE) from None

    def create_link_token(self, products: list[str], access_token: str | None = None) -> dict:
        from plaid.model.country_code import CountryCode
        from plaid.model.link_token_create_hosted_link import LinkTokenCreateHostedLink
        from plaid.model.link_token_create_request import LinkTokenCreateRequest
        from plaid.model.link_token_create_request_user import LinkTokenCreateRequestUser
        from plaid.model.link_token_transactions import LinkTokenTransactions
        from plaid.model.products import Products

        fields: dict[str, Any] = {
            "client_name": CLIENT_NAME,
            "language": "en",
            "country_codes": [CountryCode("US")],
            "user": LinkTokenCreateRequestUser(client_user_id=user_id()),
            "hosted_link": LinkTokenCreateHostedLink(),
        }
        if access_token is not None:  # update mode: the Item keeps the products it has
            fields["access_token"] = access_token
        else:
            fields["products"] = [Products(p) for p in products]
            if "transactions" in products:
                fields["transactions"] = LinkTokenTransactions(days_requested=DAYS_REQUESTED)
                # A bank's investment accounts can be added later without asking again; Plaid
                # bills it only once it's used.
                fields["additional_consented_products"] = [Products("investments")]
        request = LinkTokenCreateRequest(**fields)
        return self._call(lambda: self._api.link_token_create(request, _request_timeout=TIMEOUT))

    def get_link_token(self, link_token: str) -> dict:
        from plaid.model.link_token_get_request import LinkTokenGetRequest

        request =LinkTokenGetRequest(link_token=link_token)
        return self._call(lambda: self._api.link_token_get(request, _request_timeout=TIMEOUT))

    def exchange_public_token(self, public_token: str) -> dict:
        from plaid.model.item_public_token_exchange_request import ItemPublicTokenExchangeRequest

        request =ItemPublicTokenExchangeRequest(public_token=public_token)
        return self._call(lambda: self._api.item_public_token_exchange(request, _request_timeout=TIMEOUT))

    def get_accounts(self, access_token: str) -> dict:
        from plaid.model.accounts_get_request import AccountsGetRequest

        request =AccountsGetRequest(access_token=access_token)
        return self._call(lambda: self._api.accounts_get(request, _request_timeout=TIMEOUT))

    def transactions_sync(self, access_token: str, cursor: str | None, count: int = 500) -> dict:
        from plaid.model.personal_finance_category_version import PersonalFinanceCategoryVersion
        from plaid.model.transactions_sync_request import TransactionsSyncRequest
        from plaid.model.transactions_sync_request_options import TransactionsSyncRequestOptions

        fields: dict[str, Any] = {
            "access_token": access_token,
            "count": count,
            "options": TransactionsSyncRequestOptions(
                include_original_description=True,
                personal_finance_category_version=PersonalFinanceCategoryVersion("v2"),
            ),
        }
        if cursor is not None:  # no cursor: the Item's whole history
            fields["cursor"] = cursor
        request = TransactionsSyncRequest(**fields)
        return self._call(lambda: self._api.transactions_sync(request, _request_timeout=TIMEOUT))

    def investments_holdings(self, access_token: str) -> dict:
        from plaid.model.investments_holdings_get_request import InvestmentsHoldingsGetRequest

        request =InvestmentsHoldingsGetRequest(access_token=access_token)
        return self._call(lambda: self._api.investments_holdings_get(request, _request_timeout=TIMEOUT))

    def investments_transactions(self, access_token: str, start: date, end: date, offset: int = 0,
                                 count: int = 500, async_update: bool = False) -> dict:
        from plaid.model.investments_transactions_get_request import InvestmentsTransactionsGetRequest
        from plaid.model.investments_transactions_get_request_options import (
            InvestmentsTransactionsGetRequestOptions,
        )

        # The SDK's to_dict() already gives type and subtype as plain strings (tests check it).
        request =InvestmentsTransactionsGetRequest(
            access_token=access_token,
            start_date=start,
            end_date=end,
            options=InvestmentsTransactionsGetRequestOptions(count=count, offset=offset, async_update=async_update),
        )
        return self._call(lambda: self._api.investments_transactions_get(
            request, _request_timeout=INVESTMENTS_TRANSACTIONS_TIMEOUT
        ))

    def sandbox_public_token(self, institution_id: str, products: list[str]) -> str:
        from plaid.model.products import Products
        from plaid.model.sandbox_public_token_create_request import SandboxPublicTokenCreateRequest

        request =SandboxPublicTokenCreateRequest(
            institution_id=institution_id, initial_products=[Products(p) for p in products]
        )
        answer = self._call(lambda: self._api.sandbox_public_token_create(request, _request_timeout=TIMEOUT))
        return answer["public_token"]

    def remove_item(self, access_token: str) -> dict:
        from plaid.model.item_remove_request import ItemRemoveRequest

        request =ItemRemoveRequest(access_token=access_token)
        return self._call(lambda: self._api.item_remove(request, _request_timeout=TIMEOUT))


def _quiet(logger: logging.Logger) -> None:
    """Keep a logger and everything under it at WARNING or above, whatever the root level: the
    SDK's plaid.rest logs each response body at DEBUG, access tokens included."""
    logger.setLevel(max(logger.level, logging.WARNING))
    for child in logger.getChildren():
        _quiet(child)


def _api_error(error) -> PlaidError:  # a plaid.ApiException
    """Plaid's error_code, error_type and message from the JSON body of an error response."""
    try:
        body = json.loads(error.body)
    except (TypeError, ValueError):
        body = None
    if not isinstance(body, dict):
        body = {}
    if code := body.get("error_code"):
        return PlaidError(code, body.get("display_message") or body.get("error_message"),
                          error_type=body.get("error_type"))
    if not error.status:  # status 0: the SDK's way of saying the TLS connection failed
        return PlaidError("NETWORK", NETWORK_MESSAGE)
    return PlaidError(f"HTTP_{error.status}", f"Plaid answered with an error (HTTP {error.status}).")


def client() -> Plaid | None:
    """A Plaid client from the keys in .env, or None when they aren't filled in yet. With MONEY_DEMO
    set, .env isn't read: the demo's stand-in on a demo database, else None. With MONEY_DB set,
    PLAID_ENV picks the environment and raises ValueError when it's neither sandbox nor production;
    without it, the current workspace picks (WORKSPACE_ENV)."""
    if os.environ.get("MONEY_DEMO"):
        from money import plaid_demo  # here, not at the top: plaid_demo imports this module

        return plaid_demo.client()
    if db.workspace_mode():
        settings = load_settings(WORKSPACE_ENV[db.current_workspace()])
    else:
        settings = load_settings()
    return PlaidClient(settings) if settings else None
