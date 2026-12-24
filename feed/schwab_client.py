# feed/schwab_client.py
"""
Centralized Schwab client construction and safe API wrappers.

Token path is always absolute.
"""

import json
import logging
import os
import random
import re
import tempfile
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import date, datetime
from http import HTTPStatus
from pathlib import Path
from typing import Any, override
from urllib.parse import parse_qs, urlparse

import httpx2
from authlib.common.errors import AuthlibBaseError
from authlib.integrations.httpx_client import OAuth2Client
from filelock import FileLock
from httpx2 import USE_CLIENT_DEFAULT
from httpx2._client import UseClientDefault
from httpx2._types import AuthTypes
from schwab import auth
from schwab.client import Client
from schwab.debug import register_redactions

import time_et
from config import schwab_credentials
from option_contract import listed_expiries
from time_et import ct_clock

log = logging.getLogger(__name__)

#: a value of parsed JSON (json.loads)
type Json = dict[str, Json] | list[Json] | str | int | float | bool | None


@dataclass
class SchwabClientState:
    ok: bool
    message: str
    client: "FeedClient | None"


@dataclass
class TokenInspectionResult:
    """Structured result from inspect_token_file; its repr shows no secret value.

    `usable_sign_in`: the token and its creation time as the file holds them, when they are a
    sign-in a client can use (sign_in_problem is None), the one read of the file; else None.
    """

    file_exists: bool = False
    json_valid: bool = False
    has_creation_timestamp: bool = False
    has_token_object: bool = False
    has_access_token: bool = False
    has_refresh_token: bool = False
    has_expires_at: bool = False
    scope_value: Json = None  # the token's scope as sent; None when not sent
    message: str = ""
    usable_sign_in: tuple[dict[str, Json], int] | None = field(default=None, repr=False)


def _resolve_token_path(token_path: str) -> str:
    """Ensure token path is absolute. Idempotent if already absolute."""
    return os.path.abspath(os.path.expanduser(token_path))


#: os.replace on Windows fails with a sharing violation while a reader without the token file's
#: lock (inspect_token_file, the console's token status) has it open; the SAME write is retried.
TOKEN_REPLACE_ATTEMPTS = 5
#: the longest a writer of the token file waits for another to finish, in seconds
TOKEN_LOCK_WAIT_SEC = 10

#: how long the sign-in waits for the browser to return to the local callback (schwab-py's
#: callback_timeout)
OAUTH_CALLBACK_TIMEOUT_SEC = 900.0
#: how many of a chain round's requests, its /chains and its /quotes, are in flight at once (the
#: operator's setting), and so the sweep's asking threads and the session's connections; more at
#: once takes more of Python's one lock from the stream's reader, which then reads late
REQUESTS_AT_ONCE = 2
#: the session's connections, as many as the requests sent together, each kept through a pause
#: (httpx2 closes an idle one after 5 s): only Schwab or the network ends one, and then the next
#: request opens another (docs/DATA_FLOW.md §1)
CONNECTIONS = httpx2.Limits(
    max_connections=REQUESTS_AT_ONCE,
    max_keepalive_connections=REQUESTS_AT_ONCE,
    keepalive_expiry=None,
)


def token_file_lock(token_path: str) -> FileLock:
    """Return the token file's lock (beside it, `.lock`).

    It is held by one writer at a time across processes: the daemon's session from its look at
    the file to its write, a sign-in being saved, tools/schwab_field_inventory.py's client. One
    lock per path within a process, which its holder takes again without waiting.
    """
    return FileLock(
        _resolve_token_path(token_path) + ".lock", is_singleton=True, timeout=TOKEN_LOCK_WAIT_SEC
    )


def write_token_file_atomically(token_path: str, payload: dict[str, Any]) -> None:
    """Write schwab_token.json via temp + fsync + os.replace, under the token file's lock.

    Never a partial file, never two writers at once.

    The token writer: every Schwab client this repo builds refreshes through it
    (client_from_token_file_atomic) and every sign-in is saved by it (the OAuth exchange).
    schwab-py's own writer rewrites the file in place, so a reader in another process could
    load a torn token.
    """
    path = Path(_resolve_token_path(token_path))
    path.parent.mkdir(parents=True, exist_ok=True)
    with token_file_lock(str(path)):
        for attempt in range(1, TOKEN_REPLACE_ATTEMPTS):
            try:
                _replace_whole(path, payload)
            except PermissionError as e:
                log.warning(
                    "token replace blocked by another reader (attempt %s/%s): %s",
                    attempt,
                    TOKEN_REPLACE_ATTEMPTS,
                    e,
                )
                time.sleep(0.05 * attempt)
            else:
                return
        _replace_whole(path, payload)  # the last attempt: a refusal is raised


def _replace_whole(path: Path, payload: dict[str, Any]) -> None:
    """Write `payload` to a temp file beside `path`, synced, then put it in its place.

    The temp file is removed when any step fails, and the failure raised.
    """
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=chr(10)) as fh:
            json.dump(payload, fh, indent=2, default=str)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _token_update_func(resolved: str) -> Callable[..., None]:
    """schwab-py token_write_func: every refresh goes through write_token_file_atomically."""

    def update_token(t: dict[str, Any], *_args: object, **_kwargs: object) -> None:
        write_token_file_atomically(resolved, t)
        log.info(
            "schwab token refreshed and written; Schwab's expires_in: %s s",
            t["token"].get("expires_in"),
        )

    return update_token


def _token_read_func(resolved: str) -> Callable[[], Any]:
    def load_token() -> Any:
        with open(resolved, "rb") as f:
            return json.load(f)

    return load_token


#: response headers never written to a log
UNLOGGED_HEADERS = frozenset({"set-cookie", "cookie", "authorization", "proxy-authorization"})
#: the longest error body logged, in characters
ERROR_BODY_LOGGED = 2000
#: what httpx2 raises when a request's connection closed before Schwab's answer came: the request
#: has no answer, and a GET (idempotent) may be sent once more (RFC 9110 §9.2.2)
NO_ANSWER = (httpx2.ReadError, httpx2.WriteError, httpx2.RemoteProtocolError)
#: every way a request gets no answer: those, no network, no connection, or none in time
UNANSWERED = httpx2.TransportError
#: the wait before an endpoint's next request once Schwab answers it with a server error (5xx) or
#: it gets no answer (no network, no connection): the first, doubled for each such failure in a
#: row up to the most, counted from that answer, or from when the request with none left, each
#: wait between half of it and all of it at random (jitter); any other answer ends it
#: (docs/SOURCES.md google-retry-strategy and aws-backoff-jitter)
SERVER_ERROR_FIRST_WAIT_SEC, SERVER_ERROR_MOST_WAIT_SEC = 1.0, 30.0


@dataclass
class _Failures:
    """An endpoint's failures in a row: server errors, and requests that got no answer.

    How many, what the log calls them ("server errors", or "failures" once one of them had no
    answer), the last wait's full length, and when its next request may leave (epoch seconds,
    as request_sent stamps a request). `wait_over` is set once the wait no longer holds: the
    endpoint's first other answer, or the program's stop; a request waiting on it leaves then.
    """

    failures_in_row: int
    failures_said: str
    full_wait_sec: float
    leaves_at: float
    wait_over: threading.Event = field(default_factory=threading.Event)


def shown_path(url: httpx2.URL) -> str:
    """Return a request's path as the log shows it: an account number never written."""
    return re.sub(r"(/accounts/)[^/]+", r"\1(account)", url.path)


def request_sent(request: httpx2.Request) -> None:
    """Record the time a request leaves for Schwab (log_request reads it)."""
    request.extensions["sent"] = time_et.now()


def log_request(response: httpx2.Response) -> None:
    """Log every request to Schwab, once, when its answer is in, and stamp when it was answered.

    The line holds the endpoint, the symbol (or how many symbols, and the expiration or market
    date asked for), the status, and when it was sent and answered. An answer that is not a
    success also carries Schwab's body and headers as sent; the token endpoint's body (it holds
    tokens) and the request's headers (the bearer token) never are.
    """
    response.read()
    answered = response.extensions["answered"] = time_et.now()
    req = response.request
    path = shown_path(req.url)
    params = req.url.params
    what = " ".join(
        filter(
            None,
            [
                path,
                params.get("symbol"),
                f"{len(params['symbols'].split(','))} symbols" if "symbols" in params else None,
                params.get("fromDate"),
                params.get("date"),
            ],
        )
    )
    line = (
        f"REQUEST {req.method} {what} -> {response.status_code}"
        f" (sent {ct_clock(req.extensions['sent'])}, answered {ct_clock(answered)})"
    )
    if response.status_code < HTTPStatus.BAD_REQUEST:
        log.info(line)
        return
    body = (
        "(token endpoint: not logged)"
        if path.endswith("/oauth/token")
        else response.text[:ERROR_BODY_LOGGED]
    )
    headers = {k: v for k, v in response.headers.items() if k.lower() not in UNLOGGED_HEADERS}
    log.warning("%s | body: %s | headers: %s", line, body, headers)


class SignInRefusedError(Exception):
    """Schwab refused the sign-in (the refresh token: expired, revoked, invalid).

    Nothing is sent to Schwab until a new sign-in is saved to the token file (python
    reauth_schwab.py).
    """


class OneRefreshSession(OAuth2Client):
    """authlib's OAuth2Client, refreshing the token one request at a time.

    authlib's own (sync) client lets every request that finds the token near expiry refresh it,
    all at once. The first refreshes; each one after it finds the new token and sends its
    request with it.

    The token file is the sign-in's one record. When a refresh is due, and while Schwab refuses
    the sign-in, the session first takes a sign-in saved there with a new creation time (python
    reauth_schwab.py's; no restart), holding the file's lock, so none is saved during the refresh
    and none is written over. Once Schwab refuses a refresh (authlib raises on Schwab's answer; a
    network failure or Schwab's edge page is not one), every request raises SignInRefusedError and
    nothing is sent, until a new sign-in is saved.

    An endpoint Schwab answers with a server error (5xx), or that gives no answer, waits before
    its next request (SERVER_ERROR_FIRST_WAIT_SEC, _paced); its first other answer ends the wait.
    """

    def __init__(
        self, *args: Any, token_file: str, metadata: auth.TokenMetadata, **kwargs: Any
    ) -> None:
        super().__init__(*args, **kwargs)
        self._refresh_lock = threading.Lock()
        self._token_file, self._metadata = token_file, metadata
        self._refused: AuthlibBaseError | None = None  # Schwab's refusal, held until a new sign-in
        self._unread: str | None = None  # the token file's read failure last logged
        # the token file as last looked at (id, time, size)
        self._seen: tuple[int, int, int] | None = None
        self._pace_lock = threading.Lock()
        self._failures: dict[str, _Failures] = {}  # by endpoint path
        self._ending = threading.Event()  # set at the program's stop: no wait after a failure
        self.event_hooks["request"].append(self._paced)  # after request_sent's stamp

    def end_waits(self) -> None:
        """End every wait after a failure at once, and hold no request after (the stop)."""
        with self._pace_lock:
            self._ending.set()
            for held in self._failures.values():
                held.wait_over.set()

    @property
    def ending(self) -> threading.Event:
        """The program's stop as this session holds it (end_waits): a request's wait ends on it."""
        return self._ending

    def _paced(self, request: httpx2.Request) -> None:
        """Hold a request whose endpoint's last one failed (_failed), for its wait.

        The wait counts from _failed's `at`, so a request asked for later waits only what is left,
        and is stamped sent as it leaves; the endpoint's first other answer and the program's
        stop end it (_Failures.wait_over).
        """
        path = request.url.path
        with self._pace_lock:
            if path not in self._failures or self._ending.is_set():
                return
            held = self._failures[path]
        left = held.leaves_at - request.extensions["sent"]
        if left > 0:
            time_et.set_within_at_least(held.wait_over, left)
            request_sent(request)  # stamped again as it leaves

    def _took(self, method: str, response: httpx2.Response) -> None:
        """Count a server error (5xx) for its endpoint (_failed); any other answer ends the count.

        The endpoint then goes back to its pace, and a request waiting on it leaves now.
        """
        url, status = response.request.url, response.status_code
        if status >= HTTPStatus.INTERNAL_SERVER_ERROR:
            why = f"a server error ({status})"
            self._failed(method, url, why, response.extensions["answered"], "server errors")
            return
        with self._pace_lock:
            if url.path not in self._failures:
                return
            held = self._failures.pop(url.path)
        held.wait_over.set()
        log.info(
            "REQUEST %s %s: answered %d after %d %s in a row; back to its pace",
            method,
            shown_path(url),
            status,
            held.failures_in_row,
            held.failures_said,
        )

    def _failed(self, method: str, url: httpx2.URL, why: str, at: float, said: str) -> None:
        """Count a failure of `url`'s endpoint and set when its next request may leave.

        The wait is the last one's full length doubled, from SERVER_ERROR_FIRST_WAIT_SEC up to
        SERVER_ERROR_MOST_WAIT_SEC, at random between half of it and all of it, counted from `at`:
        when Schwab answered, or when the request it did not answer left. `why`: the failure as
        the log says it; `said`: its kind (_Failures.failures_said).
        """
        with self._pace_lock:
            count, full = 1, SERVER_ERROR_FIRST_WAIT_SEC
            if url.path in self._failures:
                held = self._failures[url.path]
                count = held.failures_in_row + 1
                full = min(SERVER_ERROR_MOST_WAIT_SEC, held.full_wait_sec * 2)
                said = said if held.failures_said == said else "failures"
            wait = random.uniform(full / 2, full)
            self._failures[url.path] = _Failures(count, said, full, at + wait)
        log.warning(
            "REQUEST %s %s: %s, %d in a row; its next one waits %.1f s",
            method,
            shown_path(url),
            why,
            count,
            wait,
        )

    @override
    def ensure_active_token(self, token: Any = None) -> bool | None:
        with self._refresh_lock:
            held = self.token  # None: no token held, so none is active
            if self._refused is None and held is not None and not held.is_expired(self.leeway):
                return True
            with token_file_lock(self._token_file):
                self._take_saved()
                if self._refused is None:
                    try:
                        return super().ensure_active_token(self.token)
                    except AuthlibBaseError as e:
                        self._refused = e
                        log.exception("%s", self._refusal_text())
            raise SignInRefusedError(self._refusal_text()) from self._refused

    @override
    def request(
        self,
        method: str,
        url: httpx2.URL | str,
        withhold_token: bool = False,
        auth: AuthTypes | UseClientDefault | None = USE_CLIENT_DEFAULT,
        **kwargs: Any,
    ) -> httpx2.Response:
        """Send the request; Schwab's answer is the access token's truth (RFC 6750 §3.1).

        A 401 whose challenge names `invalid_token` means Schwab no longer accepts the token this
        request carried, whatever its `expires_at` says (a refresh read late is stamped valid
        from when it was read, so Schwab can refuse a token its stamp calls valid): that token
        is taken as expired, so it is refreshed once, one request at a time
        (ensure_active_token), and the request is sent once more with the new one. Each send is
        answered (_answered).
        """
        sent = self.token
        response = self._answered(method, url, withhold_token, auth, **kwargs)
        challenge = response.headers.get("www-authenticate")
        if (
            response.status_code != HTTPStatus.UNAUTHORIZED
            or challenge is None
            or "invalid_token" not in challenge
        ):
            return response
        with self._refresh_lock:
            if sent is not None and self.token is sent:
                sent["expires_at"] = 0
        return self._answered(method, url, withhold_token, auth, **kwargs)

    def _answered(
        self,
        method: str,
        url: httpx2.URL | str,
        withhold_token: bool,
        auth: AuthTypes | UseClientDefault | None,
        **kwargs: Any,
    ) -> httpx2.Response:
        """Send the request; a GET whose connection closed before any answer is sent once more.

        A GET asks for the same thing however often it is sent (RFC 9110 §9.2.2: an idempotent
        request may be repeated when the connection fails before its answer is read). The first
        failure is logged; a second is raised, as is any other method's: the token request, a
        POST, made inside a GET when its token is due, is the request that failed then
        (`e.request`), and is never sent again by the GET. Its answer, or that it got none, is
        counted for its endpoint's wait after a failure (_took, _failed), once: a token request's
        by its own call, never again by the GET it was made inside.
        """
        try:
            try:
                response = super().request(method, url, withhold_token, auth, **kwargs)
            except NO_ANSWER as e:
                if e.request.method != "GET":
                    raise
                log.warning(
                    "REQUEST %s %s: no answer (%s: %s); sent once more",
                    method,
                    shown_path(httpx2.URL(url)),
                    type(e).__name__,
                    e,
                )
                response = super().request(method, url, withhold_token, auth, **kwargs)
        except UNANSWERED as e:
            if e.request.method == method:
                why = f"not answered ({type(e).__name__}: {e})"
                self._failed(method, e.request.url, why, e.request.extensions["sent"], "failures")
            raise
        self._took(method, response)
        return response

    def refusal(self) -> "str | None":
        """Return why this session holds no sign-in Schwab accepts, with what to run, else None.

        While refused, a new one saved to the token file is taken first.
        """
        with self._refresh_lock:
            if self._refused is not None:
                with token_file_lock(self._token_file):
                    self._take_saved()
            return None if self._refused is None else self._refusal_text()

    def _refusal_text(self) -> str:
        return (
            f"Schwab refused the sign-in ({self._refused}); nothing is sent to Schwab until a "
            "new sign-in is saved: python reauth_schwab.py"
        )

    def _take_saved(self) -> None:
        """Take the sign-in saved to the token file when it is a new one.

        A new one has a creation time not the one held. Taken are its token and creation time,
        the streamer's too. A file unchanged since the last look is not read again. One that
        holds no usable sign-in (sign_in_problem) is logged once.
        """
        seen = None
        try:
            st = os.stat(self._token_file)
            seen = (st.st_ino, st.st_mtime_ns, st.st_size)
        except OSError as e:
            log.debug("the token file %s could not be stated (%r)", self._token_file, e)
        if seen is not None and seen == self._seen:
            return
        self._seen = seen
        inspected = inspect_token_file(self._token_file)
        if inspected.usable_sign_in is not None:
            held, created = inspected.usable_sign_in
            self._unread = None
            if created != self._metadata.creation_timestamp:
                token: dict[str, Any] = dict(held)
                self._metadata.token, self._metadata.creation_timestamp = token, created
                self.token = token
                if self._refused is not None:
                    log.info("a new Schwab sign-in was saved: taken")
                self._refused = None
            return
        problem = sign_in_problem(inspected, self._token_file)
        if problem != self._unread:
            log.warning(
                "the token file %s holds no sign-in to take (%s)", self._token_file, problem
            )
        self._unread = problem


class FeedClient(Client):
    """schwab-py's client as Feed builds it (client_from_token_file_atomic), on Feed's session.

    `feed_session` is that session as its own type (OneRefreshSession), which schwab-py's
    `session` does not say.
    """

    def __init__(
        self,
        api_key: str,
        session: OneRefreshSession,
        *,
        token_metadata: auth.TokenMetadata,
        enforce_enums: bool,
    ) -> None:
        super().__init__(
            api_key, session, token_metadata=token_metadata, enforce_enums=enforce_enums
        )
        self.feed_session = session


def client_from_token_file_atomic(
    token_path: str,
    api_key: str,
    app_secret: str,
    *,
    enforce_enums: bool = False,
) -> FeedClient:
    """Build schwab-py's client from the token file.

    It is built as auth.client_from_access_functions builds it, with five differences: every
    token refresh is written atomically (schwab-py's writer rewrites the file in place), the
    token is refreshed by one request at a time (OneRefreshSession), the session holds
    REQUESTS_AT_ONCE connections (CONNECTIONS), every request is logged once (request_sent,
    log_request), and Schwab is reached directly: a proxy, a certificate file or a .netrc named
    in this machine's environment is not read (trust_env, the operator's setting, 2026-12-06).
    """
    resolved = _resolve_token_path(token_path)
    with token_file_lock(resolved):  # a sign-in being saved: read once it is
        metadata = auth.TokenMetadata.from_loaded_token(
            _token_read_func(resolved)(), _token_update_func(resolved)
        )
    register_redactions(metadata.token)
    session = OneRefreshSession(
        api_key,
        client_secret=app_secret,
        token=metadata.token,
        token_endpoint=auth.TOKEN_ENDPOINT,
        leeway=300,
        update_token=metadata.wrapped_token_write_func(),
        token_file=resolved,
        metadata=metadata,
        limits=CONNECTIONS,
        trust_env=False,
        event_hooks={"request": [request_sent], "response": [log_request]},
    )
    return FeedClient(api_key, session, token_metadata=metadata, enforce_enums=enforce_enums)


def end_waits(client: FeedClient) -> None:
    """End every wait for a server error on `client`'s session (OneRefreshSession.end_waits).

    The program's stop calls it, so the stop never waits on Schwab's server errors (launch.py
    waits STOP_WAIT_SEC).
    """
    client.feed_session.end_waits()


def inspect_token_file(token_path: str) -> TokenInspectionResult:
    """Inspect schwab-py token JSON at token_path (normalized to absolute). Does not log secrets."""
    out = TokenInspectionResult()
    resolved = _resolve_token_path(token_path)
    if not os.path.isfile(resolved):
        out.message = f"Token file not found at {resolved!r}"
        return out
    out.file_exists = True
    try:
        with open(resolved, encoding="utf-8") as f:
            raw = f.read()
        data: Json = json.loads(raw)
        out.json_valid = True
    except ValueError as e:  # not UTF-8 text, or not JSON
        out.message = f"Invalid JSON in token file: {e}"
        return out
    except OSError as e:
        out.message = f"Cannot read token file: {e}"
        return out

    if not isinstance(data, dict):
        out.message = "Token file root must be a JSON object"
        return out

    created = data.get("creation_timestamp")  # schwab-py's, whole seconds
    out.has_creation_timestamp = isinstance(created, int)
    tok = data.get("token")  # the schwab-py token file
    if isinstance(tok, dict):
        out.has_token_object = True
        at = tok.get("access_token")  # Schwab's OAuth token payload
        out.has_access_token = isinstance(at, str) and len(at.strip()) > 0
        rt = tok.get("refresh_token")
        out.has_refresh_token = isinstance(rt, str) and len(rt.strip()) > 0
        out.has_expires_at = "expires_at" in tok
        out.scope_value = tok["scope"] if "scope" in tok else None  # as Schwab sent it

    issues = [
        issue
        for present, issue in (
            (out.has_creation_timestamp, "missing or invalid creation_timestamp"),
            (out.has_token_object, "missing or invalid token object"),
            (out.has_access_token, "missing or empty access_token"),
            (out.has_refresh_token, "missing or empty refresh_token (not refreshable)"),
            (out.has_expires_at, "missing expires_at"),
        )
        if not present
    ]
    out.message = (
        "Token structure issues: " + "; ".join(issues)
        if issues
        else "Token file structure OK; refreshable."
    )
    if not issues and isinstance(tok, dict) and isinstance(created, int):
        out.usable_sign_in = (tok, created)
    return out


def auth_is_refreshable(inspection: TokenInspectionResult) -> bool:
    """Return True only if refresh_token is present and non-empty (inspection only; no I/O)."""
    return inspection.has_refresh_token


def sign_in_problem(inspection: TokenInspectionResult, resolved: str) -> "str | None":
    """Return why `resolved` holds no sign-in a client can use, or None when it does.

    The one rule for a client built from the file and for a sign-in saved while a client runs.
    """
    if not inspection.file_exists:
        return f"Token file not found: {resolved}. {inspection.message}"
    if not inspection.json_valid:
        return f"Schwab token file is not valid JSON at {resolved!r}. {inspection.message}"
    if not (inspection.has_creation_timestamp and inspection.has_token_object):
        return (
            "Schwab token file malformed (expected schwab-py layout with creation_timestamp and "
            f"token) at {resolved!r}. {inspection.message}"
        )
    if not inspection.has_access_token:
        return f"Schwab token file missing access_token at {resolved!r}. {inspection.message}"
    if not inspection.has_expires_at:
        return f"Schwab token file missing expires_at at {resolved!r}. {inspection.message}"
    if not auth_is_refreshable(inspection):
        return (
            f"Schwab token is NOT refreshable (refresh_token missing or empty) at {resolved!r}. "
            "Remediation: python reauth_schwab.py --manual"
        )
    return None


def build_client_from_token(
    token_path: str, api_key: str | None, app_secret: str | None
) -> SchwabClientState:
    """Build Schwab client from token file.

    token_path is normalized to absolute. A file that holds no usable sign-in is a state with
    its reason; a build that fails on one that does raises ConnectionError, its cause carried.
    """
    credentials = schwab_credentials(api_key, app_secret)
    if credentials is None:
        return SchwabClientState(
            ok=False,
            message=(
                "Schwab capability UNAVAILABLE (missing credentials, ci-placeholder "
                "credentials, or ED_CI_OFFLINE) — live client construction blocked; "
                "no Schwab API calls."
            ),
            client=None,
        )
    resolved = _resolve_token_path(token_path)
    inv = inspect_token_file(resolved)
    problem = sign_in_problem(inv, resolved)
    if problem is not None:
        return SchwabClientState(ok=False, message=problem, client=None)
    try:
        c = client_from_token_file_atomic(
            resolved,
            *credentials,
            enforce_enums=False,  # critical with your current schwab-py install
        )
        return SchwabClientState(ok=True, message="Client loaded from token file.", client=c)
    except Exception as e:
        raise ConnectionError(e) from e


def run_login_flow(
    api_key: str, app_secret: str, callback_url: str, token_path: str
) -> tuple[bool, str]:
    """Run the browser sign-in (blocking); save the token file at token_path whole.

    schwab-py starts its callback server, waits until it answers, opens the browser at Schwab's
    sign-in, and exchanges the code the browser returns for the token (auth.client_from_login_flow).
    """
    # the callback URL as configured (e.g. https://127.0.0.1:8182): one that names no host or no
    # port is refused, never a host or port filled in (schwab-py would take port 443)
    parsed = urlparse(callback_url)
    if parsed.hostname is None or parsed.port is None:
        return False, f"the callback URL names no host or no port: {callback_url!r}"
    try:
        auth.client_from_login_flow(
            api_key=api_key,
            app_secret=app_secret,
            callback_url=callback_url,
            token_path=token_path,
            token_write_func=_token_update_func(_resolve_token_path(token_path)),  # atomic
            enforce_enums=False,
            interactive=False,
            callback_timeout=OAUTH_CALLBACK_TIMEOUT_SEC,
        )
    except Exception as e:
        log.warning("OAuth login flow failed", exc_info=True)
        return False, f"OAuth flow failed: {e}"
    return True, f"Token created: {token_path}"  # the writer wrote it whole, or raised


def run_manual_flow(
    api_key: str, app_secret: str, callback_url: str, token_path: str
) -> tuple[bool, str]:
    """
    Run the manual copy-paste login flow.

    No local server — you paste the redirect URL back. Use when the browser callback fails
    (e.g. cert warning blocks the request).
    """
    try:
        auth.client_from_manual_flow(
            api_key=api_key,
            app_secret=app_secret,
            callback_url=callback_url,
            token_path=token_path,
            token_write_func=_token_update_func(_resolve_token_path(token_path)),  # atomic
            enforce_enums=False,
        )
    except Exception as e:
        log.warning("OAuth manual flow failed", exc_info=True)
        return False, f"OAuth flow failed: {e}"
    return True, f"Token created: {token_path}"  # the writer wrote it whole, or raised


def complete_oauth_from_redirect_url(
    redirect_url: str,
    *,
    api_key: str,
    app_secret: str,
    callback_url: str,
    token_path: str,
) -> tuple[bool, str]:
    """
    Finish OAuth when the browser already redirected but the callback did not save the token.

    The local callback server did not persist the token (common: self-signed cert warning on
    127.0.0.1:8182).
    """
    url = redirect_url.strip()
    if not url:
        return False, "Redirect URL is empty."
    qs = parse_qs(urlparse(url).query)  # each parameter's values; one left blank is not listed
    if "code" not in qs:
        return False, "Redirect URL missing OAuth code query parameter."
    state = qs["state"][0] if "state" in qs else None

    resolved = _resolve_token_path(token_path)
    auth_context = auth.get_auth_context(api_key, callback_url, state=state)
    token_write_func = _token_update_func(resolved)  # atomic, never in place
    try:
        auth.client_from_received_url(
            api_key,
            app_secret,
            auth_context,
            url,
            token_write_func,
            asyncio=False,
            enforce_enums=False,
        )
    except Exception as e:
        log.warning("OAuth token exchange failed", exc_info=True)
        return False, f"OAuth token exchange failed: {e}"
    return True, f"Token created: {resolved}"  # the writer wrote it whole, or raised


def safe_get_chain(
    client: Client,
    ticker: str,
    *,
    strike_range: str,
    from_date: date | None = None,
    to_date: date | None = None,
) -> httpx2.Response:
    # the strikes by `strike_range` ("ALL": every strike), never by a count of strikes round the
    # price, which leaves strikes out
    # (tests/fixtures/real_spy_strike_count_vs_strike_range_all_evidence.json). The stock's quote
    # is not asked for: the stream pushes it (AGENTS.md rule 3). schwab-py sends no parameter
    # given as None.
    return client.get_option_chain(
        ticker, strike_range=strike_range, from_date=from_date, to_date=to_date
    )


def option_expiries(
    client: Client, ticker: str, today: date
) -> tuple[list[date] | None, httpx2.Response]:
    """Return Schwab's expiration chain (/marketdata/v1/expirationchain) for `ticker`.

    It is (its expiries from `today` on, option_contract.listed_expiries, its response). The
    expiries are None when Schwab does not answer 200.
    """
    resp = client.get_option_expiration_chain(ticker)
    if resp.status_code != HTTPStatus.OK:
        return None, resp
    return listed_expiries(resp.json(), today), resp


#: Schwab's answer to one request, as Feed hands it on
type Answer = httpx2.Response


def safe_get_quotes(client: Client, symbols: "list[str]") -> httpx2.Response:
    """One request to Schwab's quotes endpoint (/marketdata/v1/quotes) for `symbols`.

    The quote fields only; Schwab's response.
    """
    return client.get_quotes(symbols, fields=["quote"])


def get_fund_quotes(client: Client, symbols: "list[str]") -> httpx2.Response:
    """One request to Schwab's quotes endpoint for funds: their quote and fundamental fields.

    The fundamental block carries a fund's fundLeverageFactor and sharesOutstanding; Schwab's
    response.
    """
    return client.get_quotes(symbols, fields=["quote", "fundamental"])


def not_answered(resp: httpx2.Response) -> bool:
    """Tell whether Schwab refused a request (429) or failed it (a server error, 5xx).

    Either is no answer to what was asked: the watchlist's check is sent again
    (chain_sweep.asked_again_if_refused), never read as Schwab's word on the ticker.
    """
    return (
        resp.status_code == HTTPStatus.TOO_MANY_REQUESTS
        or resp.status_code >= HTTPStatus.INTERNAL_SERVER_ERROR
    )


def check_ticker(resp: httpx2.Response, ticker: str) -> tuple[bool, int, object]:
    """Read Schwab's /quotes answer `resp` for `ticker`: (it quotes it, the status, the answer).

    The answer as sent. Schwab quotes it when it answered 200 with a quote for it; a 200 that
    names it in errors.invalidSymbols, or does not quote it, is Schwab's word that it does not.
    """
    try:
        answer: Json = resp.json()
    except ValueError:
        return False, resp.status_code, resp.text
    quoted = resp.status_code == HTTPStatus.OK and isinstance(answer, dict) and ticker in answer
    return quoted, resp.status_code, answer


def get_market_hours(client: Client, day: date) -> httpx2.Response:
    """One request to Schwab's markets endpoint for equity and option hours on `day`.

    Schwab's response.
    """
    return client.get_market_hours(
        [Client.MarketHours.Market.EQUITY, Client.MarketHours.Market.OPTION], date=day
    )


def get_price_history(
    client: Client,
    ticker: str,
    shape: tuple[str, int | None, str, int],
    end: datetime,
    start: datetime | None = None,
    *,
    extended: bool,
) -> httpx2.Response:
    """One request to Schwab's price history endpoint for `ticker`.

    `shape` is (period type, period, frequency type, frequency), as schwab-py names them; the
    candles end at `end`, and with a `start` (and no period) begin there; `extended` asks for
    the extended hours' candles too (needExtendedHoursData). Schwab's response.
    """
    period_type, period, frequency_type, frequency = shape
    return client.get_price_history(
        ticker,
        period_type=period_type,
        period=period,
        frequency_type=frequency_type,
        frequency=frequency,
        start_datetime=start,
        end_datetime=end,
        need_extended_hours_data=extended,
    )


#: GET /quotes as schwab-py sends it (safe_get_quotes): its URL is what Schwab's edge measures
QUOTES_URL = "https://api.schwabapi.com/marketdata/v1/quotes"
#: The longest /quotes URL one request carries, in characters: ours, measured with SPY's
#: contracts, to the symbol: 8,897 characters (368 symbols) answered 200; 8,921 (369)
#: refused 400 by Schwab's edge (AkamaiGHost) before its API. Schwab's documentation states no
#: limit; its support's "not more than 300 symbols" is guidance, not a limit
#: (docs/schwab/schwab_support_emails_2026_10_06.txt).
QUOTES_URL_MAX = 8_897


def quotes_batch(symbols: Iterable[str]) -> int:
    """Return how many of `symbols`, from the first, one /quotes request carries (at least one).

    As many as keep its URL, as safe_get_quotes sends it, within QUOTES_URL_MAX: the URL's
    length with no symbol, then each symbol as httpx2 encodes it, and between two a comma (%2C).
    """
    length = len(str(httpx2.URL(QUOTES_URL, params={"symbols": "", "fields": "quote"})))
    taken = 0
    for symbol in symbols:
        length += len(str(httpx2.QueryParams({"s": symbol}))) - len("s=") + (3 if taken else 0)
        if length > QUOTES_URL_MAX:
            return max(taken, 1)
        taken += 1
    return taken


def flatten_chain_contracts(c_json: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a Schwab chain response into a flat contract list.

    The chain sweep's one reader of a chain answer (ChainSweep.fetch_chain). It reads
    callExpDateMap.* / putExpDateMap.* and the chain's interestRate and dividendYield, which
    each contract carries as sent; no derivation. A side Schwab did not send holds no contract;
    an answer not in Schwab's shape (a map of expiries, each a map of strikes, each a list of
    contracts) raises, and the sweep fails that ticker with the error, never a chain with
    contracts left out.
    """
    out: list[dict[str, Any]] = []
    # the chain sends its interest rate and dividend yield once, at the top; each contract
    # carries them as sent, so a stored contract can be priced on its own
    chain_fields = {k: c_json[k] for k in ("interestRate", "dividendYield") if k in c_json}
    for side_key in ("callExpDateMap", "putExpDateMap"):
        side_map: dict[str, dict[str, list[dict[str, Any]]]] = (
            c_json[side_key] if side_key in c_json else {}
        )
        for exp_map in side_map.values():
            for strike_list in exp_map.values():
                out.extend({**chain_fields, **ct} for ct in strike_list)
    return out
