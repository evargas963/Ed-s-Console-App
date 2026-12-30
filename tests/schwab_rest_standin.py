"""Schwab's REST host, played by a local server.

For tests that run the daemon's chain sweep through the real schwab-py client
(schwab_client.client_from_token_file_atomic, as the daemon builds it).

It answers the expiration chain (each ticker's captured expiry, and PASSED, which has passed), the
chain of a captured expiry in Schwab's chain shape, the quotes of the symbols asked for from the
captured quotes, and the price history of a ticker's series as Schwab answered it. Every request is
recorded once answered: (path, query, started, answered, the client's port).

Real data: SPY's 2026-11-20 chain and its quotes
(fixtures/real_spy_2026_11_20_chain_and_quotes.json), Schwab's /chains answer for TSLA's 2026-10-09
expiry as sent (fixtures/real_schwab_chain_tsla_2026_10_09.json, captured 2026-10-08; its quotes
were not captured), and SPY's and TSLA's /pricehistory answers of 2026-10-07 09:57 UTC
(fixtures/real_pricehistory_spy_tsla_2026_10_07.json: 1-minute, 15-minute and daily candles;
fixtures/real_pricehistory_5m_30m_spy_tsla_2026_10_07.json: 5- and 30-minute candles), SPY's, AMD's
and TSLA's weekly and monthly /pricehistory answers of 2026-11-12
(fixtures/real_pricehistory_weekly_monthly_2026_11_12.json), and
Schwab's /quotes answer for each of SPY, TSLA, SPCX, META, QQQ, IWM and ZQZQZ asked alone, as the
daemon's watchlist check asks (fixtures/real_schwab_quotes_watchlist_check_2026_10_07.json; ZQZQZ is
named in errors.invalidSymbols), Schwab's /quotes answer for the leveraged funds with their
fundamental fields (fixtures/real_leveraged_fund_quotes_2026_12_11.json), Schwab's /markets
answer for every date it answered on 2026-10-07
(fixtures/real_schwab_markets_2026_10_07.json), each chain's isIndex from a /chains
answer Schwab sent for the ticker on 2026-10-08
(fixtures/real_schwab_chain_top_level_spy_tsla_2026_10_08.json), and Schwab's edge 403 page
(fixtures/real_schwab_akamai_403_2026_10_03.json).
STAND-INS: the expiration chains; an answer other than 200 (its body); the refreshed token
(REFRESHED); the body of Schwab's refusal of the sign-in (REFUSED); the user preferences
(`stream_url`: where schwab-py's StreamClient finds the streamer, tests/schwab_stream_standin.py);
a /markets date outside the capture, answered with Schwab's captured 400 for that side (2026-09-29:
more than 7 days back; 2027-10-08: more than a year ahead); Schwab's host's certificate and the
authority that signs it (`tunnel_env`).
"""

from __future__ import annotations

import json
import socket
import ssl
import struct
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import override
from urllib.parse import parse_qs, urlparse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

import time_et
from feed import schwab_client as sc
from option_contract import OptionContract, flatten_chain_contracts

FX = Path(__file__).resolve().parent / "fixtures"
SPY = json.loads((FX / "real_spy_2026_11_20_chain_and_quotes.json").read_text(encoding="utf-8"))
SPY_QUOTES = {s: e for q in SPY["quotes"] for s, e in q["reply"].items()}
_TSLA_ANSWER = json.loads(
    (FX / "real_schwab_chain_tsla_2026_10_09.json").read_text(encoding="utf-8")
)["answer"]
TSLA = {"chain": flatten_chain_contracts(_TSLA_ANSWER), "spot": _TSLA_ANSWER["underlyingPrice"]}
#: ticker -> (its captured expiry, its captured contracts, Schwab's underlying price in the capture)
CHAINS = {
    "SPY": ("2026-11-20", SPY["chain"], SPY["spot"]),
    "TSLA": ("2026-10-09", TSLA["chain"], TSLA["spot"]),
}
PASSED = "2026-08-27"
EXPIRATIONS, CHAIN, QUOTES, PRICEHISTORY = (
    "/marketdata/v1/expirationchain",
    "/marketdata/v1/chains",
    "/marketdata/v1/quotes",
    "/marketdata/v1/pricehistory",
)
MARKETS = "/marketdata/v1/markets"
#: Schwab's body to a /markets request it refused (429), as sent: blank lines, no JSON (the
#: program's log, 2026-12-07 23:00 CT, /markets for 2026-12-02 and 2026-12-03)
MARKETS_REFUSED_BODY = b"\n            \n        "
#: ticker -> the top level of a /chains answer Schwab sent for it (its isIndex, as sent)
TOP_LEVEL = {
    tk: a["top_level"]
    for tk, a in json.loads(
        (FX / "real_schwab_chain_top_level_spy_tsla_2026_10_08.json").read_text(encoding="utf-8")
    )["answers"].items()
}
#: date -> Schwab's captured /markets answer (status, body as sent)
MARKETS_ANSWERS = json.loads(
    (FX / "real_schwab_markets_2026_10_07.json").read_text(encoding="utf-8")
)["answers"]
PREFERENCES = "/trader/v1/userPreference"
#: Schwab's /quotes answer for the leveraged funds, quote and fundamental, of 2026-12-11 (the six
#: funds listed on 2026-12-25 and AMZN's three listed on 2026-12-27, each as Schwab answered that
#: day), and the `fields` such a request carries
FUND_QUOTES = (
    json.loads((FX / "real_leveraged_fund_quotes_2026_12_11.json").read_text(encoding="utf-8"))
    | json.loads(
        (FX / "real_leveraged_fund_quotes_added_2026_12_25.json").read_text(encoding="utf-8")
    )
    | json.loads(
        (FX / "real_leveraged_fund_quotes_added_2026_12_27.json").read_text(encoding="utf-8")
    )
)
FUND_FIELDS = "quote,fundamental"
#: ticker -> Schwab's captured /quotes answer to it asked alone (status and body)
CHECKS = {
    a["ticker"]: a
    for a in json.loads(
        (FX / "real_schwab_quotes_watchlist_check_2026_10_07.json").read_text(encoding="utf-8")
    )["answers"]
}
#: (symbol, frequencyType, frequency) -> Schwab's captured /pricehistory answer
HISTORY = {
    (a["symbol"], a["params"]["frequencyType"], a["params"]["frequency"]): a
    for name in (
        "real_pricehistory_spy_tsla_2026_10_07.json",
        "real_pricehistory_5m_30m_spy_tsla_2026_10_07.json",
        "real_pricehistory_weekly_monthly_2026_11_12.json",
        "real_index_futures_closes_2026_12_25.json",
    )
    for a in json.loads((FX / name).read_text(encoding="utf-8"))["answers"]
}
TOKEN = "/v1/oauth/token"
#: Schwab's edge 403 page, as captured
EDGE_403 = json.loads((FX / "real_schwab_akamai_403_2026_10_03.json").read_text(encoding="utf-8"))
#: Schwab's body to each /quotes request it answered 500 on 2026-11-23 from 08:06 to 08:46 CT, 22
#: bytes as production's stream_capture log of that day records them (content-type
#: application/json)
SERVER_ERROR_BODY = b"\n            \n        "
#: a refreshed token (stand-in)
REFRESHED = {
    "access_token": "new-access",
    "refresh_token": "r",
    "token_type": "Bearer",
    "expires_in": 1800,
    "scope": "api",
    "id_token": "i",
}
#: Schwab's answer refusing the daemon's refresh token, built from production's stream_capture log
#: (stand-in for the body, which the log does not keep): its status
#: ("REQUEST POST /v1/oauth/token -> 400") and authlib's error and description, Schwab's own
#: `error` and `error_description`
REFUSED = {
    "error": "unsupported_token_type",
    "error_description": '400 Bad Request: "{"error_description":'
    '"Refresh token is invalid, expired or '
    'revoked","error":"invalid_grant"}"',
}


#: Schwab's challenge on a data request whose access token expired, as production's stream_capture
#: log of 2026-11-05 07:09 CT records it (a 401 with an empty body)
INVALID_TOKEN = (
    'Bearer realm="null",error="invalid_token",'
    'error_description="keymanagement.service.access_token_expired: Access Token expired"'
)


#: Schwab's host, as schwab-py names it for the sign-in (auth.TOKEN_ENDPOINT, read through Feed,
#: the one module that imports schwab-py)
SCHWAB_HOST = urlparse(sc.auth.TOKEN_ENDPOINT).hostname
#: the key usage of each certificate tunnel_env makes: the authority signs, the host's key signs
#: its side of the TLS handshake (an EC key)
_SIGNS = {
    "content_commitment": False,
    "key_encipherment": False,
    "data_encipherment": False,
    "key_agreement": False,
    "encipher_only": False,
    "decipher_only": False,
}


#: the name of the certificate authority tunnel_env makes, which signs the stand-in's certificate
_AUTHORITY = "Ed Console test authority"
#: when each certificate tunnel_env makes is valid: fixed, so no test reads the clock for it
_VALID = (datetime(2026, 1, 1, tzinfo=UTC), datetime(2126, 1, 1, tzinfo=UTC))


def _certified(
    subject: str,
    key: ec.EllipticCurvePrivateKey,
    issuer: str,
    signer: ec.EllipticCurvePrivateKey,
    authority: bool,
) -> x509.Certificate:
    """Return a certificate for `subject`'s key, signed by `signer`, valid through _VALID.

    With what Python's strict check (ssl.VERIFY_X509_STRICT, on by default in Python 3.13) asks
    of each: basic constraints and key usage, each key's identifier, and the authority's on the
    host's; the host's names its host (subject alternative name) and serves TLS.
    """
    public = key.public_key()
    built = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, subject)]))
        .issuer_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer)]))
        .public_key(public)
        .serial_number(x509.random_serial_number())
        .not_valid_before(_VALID[0])
        .not_valid_after(_VALID[1])
        .add_extension(x509.BasicConstraints(ca=authority, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, key_cert_sign=authority, crl_sign=authority, **_SIGNS
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(public), critical=False)
    )
    if not authority:
        built = (
            built.add_extension(x509.SubjectAlternativeName([x509.DNSName(subject)]), False)
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(signer.public_key()), False
            )
        )
    return built.sign(signer, hashes.SHA256())


def chain_payload(ticker: str) -> dict:
    """Return the captured chain in Schwab's chain shape."""
    expiry, contracts, spot = CHAINS[ticker]
    out = {
        "symbol": ticker,
        "isIndex": TOP_LEVEL[ticker]["isIndex"],
        "numberOfContracts": len(contracts),
        "callExpDateMap": {},
        "putExpDateMap": {},
    }
    if spot is not None:
        out["underlyingPrice"] = spot
    for ct in contracts:
        side = "callExpDateMap" if ct["putCall"] == "CALL" else "putExpDateMap"
        out[side].setdefault(f"{expiry}:{ct['daysToExpiration']}", {}).setdefault(
            str(ct["strikePrice"]), []
        ).append(ct)
    return out


class _Handler(BaseHTTPRequestHandler):
    """One request to the stand-in, answered as its server's LocalSchwab says (_Server)."""

    protocol_version = "HTTP/1.1"

    @property
    def _schwab(self) -> LocalSchwab:
        """Return the LocalSchwab this request's server answers for (_Server)."""
        server = self.server
        assert isinstance(server, _Server), server
        return server.schwab

    def do_GET(self):
        outer = self._schwab
        started = time_et.elapsed()
        url = urlparse(self.path)
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        if outer.drop_next:
            self._drop(url.path, query, started, outer.drop_next.pop(0))
            return
        if outer.edge:
            self._edge(url.path, query, started)
            return
        if self.headers.get("Authorization") in {f"Bearer {a}" for a in outer.expired}:
            if outer.refused_together:
                outer.hold_refused()
            self._send(
                url.path,
                query,
                started,
                401,
                "application/json",
                b"",
                (("WWW-Authenticate", INVALID_TOKEN),),
            )
            return
        status, body = outer.answer(url.path, query)
        self._send(
            url.path,
            query,
            started,
            status,
            "application/json",
            body if isinstance(body, bytes) else json.dumps(body).encode(),
        )

    def do_POST(self):
        outer = self._schwab
        started = time_et.elapsed()
        sent = self.rfile.read(int(self.headers["Content-Length"])).decode()
        form = {k: v[0] for k, v in parse_qs(sent).items()}  # recorded as the request's query
        if outer.token == "edge":
            self._edge(TOKEN, form, started)
            return
        if outer.token == "drops":
            self._drop(TOKEN, form, started, "close")
            return
        refused = outer.token == "refuses"
        self._send(
            TOKEN,
            form,
            started,
            400 if refused else 200,
            "application/json",
            json.dumps(REFUSED if refused else REFRESHED).encode(),
        )

    def do_CONNECT(self):
        """Open the tunnel a client asks its proxy for (RFC 9110 §9.3.6), and answer inside it.

        Inside, the stand-in speaks TLS as Schwab's host (tunnel_env's certificate), so each
        request the client sends Schwab's host is answered here as any other.
        """
        outer = self._schwab
        outer.tunnels.append(self.path)
        self.send_response(200, "Connection established")
        self.end_headers()
        assert outer.tls is not None, "a tunnel is asked for once tunnel_env made Schwab's TLS"
        self.connection = outer.tls.wrap_socket(self.connection, server_side=True)
        self.rfile = self.connection.makefile("rb")
        self.wfile = self.connection.makefile("wb")

    def _drop(self, path: str, query: dict, started: float, how: str):
        # no answer. "close": the connection ends once this returns (the server's
        # shutdown_request). "reset": the socket is closed here with nothing left to linger
        # (SO_LINGER 0), so its last reference, closed before the server's own shutdown, sends a
        # reset and never a close
        self._schwab.requests.append((path, query, started, None, self.client_address[1], None))
        if how == "reset":
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            self.connection.close()
        self.close_connection = True

    def _edge(self, path: str, query: dict, started: float):
        self._send(
            path,
            query,
            started,
            403,
            "text/html",
            EDGE_403["body"].encode(),
            (("Server", EDGE_403["headers"]["server"]),),
        )

    def _send(
        self,
        path: str,
        query: dict,
        started: float,
        status: int,
        ctype: str,
        data: bytes,
        headers: tuple = (),
    ):
        # recorded before the answer leaves, so a client holding the answer finds its request
        outer = self._schwab
        with outer.arrived:
            outer.requests.append(
                (
                    path,
                    query,
                    started,
                    time_et.elapsed(),
                    self.client_address[1],
                    self.headers.get("Authorization"),
                )
            )
            outer.arrived.notify_all()
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for name, value in headers:
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(data)

    @override
    def log_message(self, format: str, *args: object) -> None:
        pass


class _Server(ThreadingHTTPServer):
    """The stand-in's server, on a free port: each request's handler answers for `schwab`."""

    daemon_threads = True

    def __init__(self, schwab: LocalSchwab):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.schwab = schwab


class LocalSchwab:
    """The local server, on HTTP/1.1.

    `quotes_status`: the quotes endpoint's answer while not 200, with `quotes_error` as its body
    (SERVER_ERROR_BODY: Schwab's to its 500s); `throttle_quotes`: how many of
    the next quotes requests are answered 429; `throttle_markets`: how many of the next /markets
    requests are answered 429 (INDUCED: when; its body Schwab's, MARKETS_REFUSED_BODY);
    `quotes_hold`: (a contract, n): the quotes request that begins with it is answered only once
    n quotes requests have arrived, and 503 after 5 seconds without them; `quotes_body`: while
    set, the quotes endpoint answers 200 with these bytes as its body;
    `refuse_chain`: tickers whose next chain request is answered 502; `throttle_chain`: tickers
    whose next chain request is answered 429; `mark_chain`: ticker -> the top-level field its
    next chain answer carries and its value (INDUCED: Schwab has sent isDelayed and
    isChainTruncated false, and as numberOfContracts the contracts in the answer, in every answer
    recorded); `withheld`: symbols the
    quotes answer leaves out; `quotes_together`: while set, a quotes request, a watchlist
    check too, is answered only once that many are waiting together (a barrier), and 503 after 5
    seconds alone;
    `chains_together`: the same for a chain request; `more_expiries`: expiry dates every
    expiration chain lists beside the ticker's captured one (STAND-IN: each answered with the
    captured contracts); `invalid`:
    SPY contracts (their /chains entries) served in SPY's
    chain answer, which the quotes answer names in Schwab's errors entry
    (`{"errors": {"invalidSymbols": [...]}}`) instead of quoting them; `unnamed`: SPY contracts
    served in SPY's chain answer with no symbol (INDUCED: Schwab has sent none); `stream_url`: the
    streamer
    the user preferences name (tests/schwab_stream_standin.LocalStreamer.url); `token`: the token
    endpoint's answer ("refreshes": REFRESHED; "refuses": REFUSED, 400; "edge": EDGE_403;
    "drops": the connection ended with no answer, INDUCED);
    `expired`: access tokens a data request carrying one is answered 401 for, with Schwab's
    INVALID_TOKEN challenge; `refused_together`: while set, the first such request is answered
    once a second has come, and each after it once a request carries the refreshed token
    (REFRESHED), 5 s at most (hold_refused); `edge`:
    while set, every data request is answered with EDGE_403; `drop_next`: how each of the next
    data requests' connections is ended with no answer, in order: "close" (the server closes it)
    or "reset" (it resets it), INDUCED, as Schwab's end reset two on 2026-11-18 and 2026-11-20.
    Each request is recorded as (path, query, started, answered, the client's port, its
    Authorization), a token request's form as its query, and a dropped one as answered None;
    each tunnel a client opened through it as a proxy, by the host and port it asked for
    (`tunnels`, tunnel_env).
    """

    #: every stand-in not yet closed; tests/conftest.py closes them after each test
    open_now: list[LocalSchwab] = []

    def __init__(self, stream_url: str | None = None):
        self.stream_url = stream_url
        self.clients: list[sc.FeedClient] = []  # each client handed out, closed with the stand-in
        self.requests: list = []
        self.arrived = threading.Condition()  # notified as each request is recorded
        self.tunnels: list[str] = []
        self.tls: ssl.SSLContext | None = (
            None  # Schwab's host's side of TLS, once tunnel_env made it
        )
        self.token = "refreshes"
        self.expired: set[str] = set()
        self.refused_together = False
        self._refused_seen = 0
        self.edge = False
        self.drop_next: list[str] = []
        self.quotes_status = 200
        self.quotes_error: dict | bytes = {}
        self.throttle_quotes = 0
        self.throttle_markets = 0
        self.quotes_hold: tuple[str, int] | None = None
        self._quotes_arrived = threading.Condition()  # with how many quotes requests have come
        self._quotes_seen = 0
        self.quotes_body: bytes | None = None
        self.refuse_chain: set[str] = set()
        self.throttle_chain: set[str] = set()
        self.mark_chain: dict[str, tuple[str, object]] = {}
        self.withheld: set[str] = set()
        self.quotes_together: threading.Barrier | None = None
        self.chains_together: threading.Barrier | None = None
        self.more_expiries: list[str] = []
        self.invalid: list[dict] = []
        self.unnamed: list[dict] = []
        #: INDUCED: while set, the user preferences are answered once it is set, or after 5 s, as
        #: a slow answer is; `preferences_asked` is set as their request arrives
        self.preferences_hold: threading.Event | None = None
        self.preferences_asked = threading.Event()
        self.server = _Server(self)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        LocalSchwab.open_now.append(self)

    def answer(self, path: str, query: dict) -> tuple[int, dict | bytes]:
        """Schwab's answer to a request for `path` with `query` (/quotes: any other path)."""
        by_path = {
            EXPIRATIONS: self._expirations,
            CHAIN: self._chain,
            PRICEHISTORY: self._pricehistory,
            MARKETS: self._markets,
            PREFERENCES: self._preferences,
        }
        return by_path.get(path, self._quotes)(query)

    def _expirations(self, query: dict) -> tuple[int, dict]:
        dates = [PASSED, CHAINS[query["symbol"]][0], *self.more_expiries]
        return 200, {"expirationList": [{"expirationDate": d} for d in dates]}

    def _chain(self, query: dict) -> tuple[int, dict]:
        if query["symbol"] in self.refuse_chain:
            self.refuse_chain.discard(query["symbol"])
            return 502, {}
        if query["symbol"] in self.throttle_chain:
            self.throttle_chain.discard(query["symbol"])
            return 429, {}
        if self.chains_together is not None:
            try:
                self.chains_together.wait(5)
            except threading.BrokenBarrierError:
                return 503, {}
        payload = chain_payload(query["symbol"])
        for ct in (*self.invalid, *self.unnamed) if query["symbol"] == "SPY" else ():
            side = "callExpDateMap" if ct["putCall"] == "CALL" else "putExpDateMap"
            payload[side].setdefault(
                f"{ct['expirationDate'][:10]}:{ct['daysToExpiration']}", {}
            ).setdefault(str(ct["strikePrice"]), []).append(ct)
            payload["numberOfContracts"] += 1
        if query["symbol"] in self.mark_chain:
            mark, sent = self.mark_chain.pop(query["symbol"])
            payload[mark] = sent
        return 200, payload

    @staticmethod
    def _pricehistory(query: dict) -> tuple[int, dict]:
        return 200, HISTORY[(query["symbol"], query["frequencyType"], query["frequency"])]["body"]

    def _markets(self, query: dict) -> tuple[int, bytes]:
        if self.throttle_markets:
            self.throttle_markets -= 1
            return 429, MARKETS_REFUSED_BODY
        day = query["date"]
        a = MARKETS_ANSWERS[
            day
            if day in MARKETS_ANSWERS
            else ("2026-09-29" if day < "2026-09-29" else "2027-10-08")
        ]
        return a["status"], a["body"].encode()

    def _preferences(self, _query: dict) -> tuple[int, dict]:
        self.preferences_asked.set()
        if self.preferences_hold is not None:
            self.preferences_hold.wait(5)
        return 200, {
            "streamerInfo": [
                {
                    "streamerSocketUrl": self.stream_url,
                    "schwabClientCustomerId": "c",
                    "schwabClientCorrelId": "r",
                    "schwabClientChannel": "N9",
                    "schwabClientFunctionId": "APIAPP",
                }
            ]
        }

    def _quotes(self, query: dict) -> tuple[int, dict | bytes]:
        if query.get("fields") == FUND_FIELDS and self.quotes_body is None:
            # the leveraged funds' request (ChainSweep.fetch_funds): Schwab's captured answer
            # for the funds asked, apart from the contracts' quotes the controls below shape
            if self.quotes_status != 200:
                return self.quotes_status, self.quotes_error
            return 200, {s: FUND_QUOTES[s] for s in query["symbols"].split(",") if s in FUND_QUOTES}
        if self.quotes_together is not None:
            try:
                self.quotes_together.wait(5)
            except threading.BrokenBarrierError:
                return 503, {}
        if self.quotes_status != 200:
            return self.quotes_status, self.quotes_error
        with self._quotes_arrived:
            self._quotes_seen += 1
            self._quotes_arrived.notify_all()
            if self.throttle_quotes:
                self.throttle_quotes -= 1
                return 429, {}
            hold = self.quotes_hold
            if (
                hold is not None
                and query["symbols"].startswith(hold[0] + ",")
                and not self._quotes_arrived.wait_for(lambda: self._quotes_seen >= hold[1], 5)
            ):
                return 503, {}
        if query["symbols"] in CHECKS:
            return CHECKS[query["symbols"]]["status"], CHECKS[query["symbols"]]["body"]
        if self.quotes_body is not None:
            return 200, self.quotes_body
        asked = query["symbols"].split(",")
        answer = {s: SPY_QUOTES[s] for s in asked if s in SPY_QUOTES and s not in self.withheld}
        named = [s for s in asked if s in {ct["symbol"] for ct in self.invalid}]
        if named:
            answer["errors"] = {"invalidSymbols": named}
        return 200, answer

    def asked(self, path: str) -> list[dict]:
        """Return the query of each request to `path`, in order."""
        return [q for p, q, *_ in self.requests if p == path]

    def hold_refused(self) -> None:
        """Hold a request refused for its token (`refused_together`).

        The first until a second is refused too, each after it until a request carries the
        refreshed token: the second is answered once the first has been refreshed and sent again.
        """
        carried = f"Bearer {REFRESHED['access_token']}"
        with self.arrived:
            self._refused_seen += 1
            self.arrived.notify_all()
            if self._refused_seen == 1:
                self.arrived.wait_for(lambda: self._refused_seen >= 2, 5)
            else:
                self.arrived.wait_for(lambda: any(r[5] == carried for r in self.requests), 5)

    def tunnel_env(self, folder: Path) -> dict[str, str]:
        """Return the settings that send a process's requests for Schwab's host here.

        httpx's own (schwab-py's sign-in builds its own httpx client, naming Schwab's host
        itself): its proxy, which it asks to tunnel to Schwab's host (HTTPS_PROXY), inside which
        the stand-in speaks TLS as that host, and the one certificate authority it trusts
        (SSL_CERT_FILE): one made here, which signs the stand-in's certificate for Schwab's host.
        A request that reached Schwab's own host would fail its TLS check, so none can. The local
        addresses are reached directly (NO_PROXY): the sign-in's own callback server.
        """
        assert SCHWAB_HOST is not None, "schwab-py's token endpoint names Schwab's host"
        authority_key, host_key = (ec.generate_private_key(ec.SECP256R1()) for _ in range(2))
        authority = _certified(_AUTHORITY, authority_key, _AUTHORITY, authority_key, True)
        host = _certified(SCHWAB_HOST, host_key, _AUTHORITY, authority_key, False)
        trusted, served = folder / "authority.pem", folder / "schwab_host.pem"
        trusted.write_bytes(authority.public_bytes(serialization.Encoding.PEM))
        served.write_bytes(
            host.public_bytes(serialization.Encoding.PEM)
            + host_key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.tls.load_cert_chain(served)
        return {
            "HTTPS_PROXY": f"http://127.0.0.1:{self.server.server_address[1]}",
            "SSL_CERT_FILE": str(trusted),
            "NO_PROXY": "127.0.0.1",
        }

    def client(self, tmp_path, expires_in_sec: float = 3600) -> sc.FeedClient:
        """Return the daemon's client, its requests delivered here, from token_file's file."""
        return self.delivering_here(
            sc.client_from_token_file_atomic(self.token_file(tmp_path, expires_in_sec), "k", "s")
        )

    def delivering_here(self, client: sc.FeedClient) -> sc.FeedClient:
        """`client`, every request it sends delivered here instead of Schwab's host.

        The token refresh included (schwab-py and the token endpoint name that host themselves).
        """
        port = self.server.server_address[1]

        def deliver(request) -> None:
            request.url = request.url.copy_with(scheme="http", host="127.0.0.1", port=port)

        client.feed_session.event_hooks["request"].append(deliver)
        self.clients.append(client)  # closed with the stand-in
        return client

    def token_file(self, tmp_path, expires_in_sec: float = 3600) -> str:
        """Write a token file (tmp_path / schwab_token.json) expiring in `expires_in_sec`.

        Its token is far from expiry by default; it is saved whole as every writer of it saves
        one (sc.write_token_file_atomically).
        """
        tok = tmp_path / "schwab_token.json"
        sc.write_token_file_atomically(
            str(tok),
            {
                "creation_timestamp": int(time_et.now()),
                "token": {
                    "access_token": "a",
                    "refresh_token": "r",
                    "token_type": "Bearer",
                    "expires_in": 1800,
                    "expires_at": int(time_et.now() + expires_in_sec),
                },
            },
        )
        return str(tok)

    def close(self) -> None:
        """Stop serving, close the listening socket and every client handed out.

        shutdown() only ends serve_forever; server_close() closes the socket (socketserver).
        Closing again does nothing more.
        """
        self.server.shutdown()
        self.server.server_close()
        for client in self.clients:
            client.feed_session.close()
        if self in LocalSchwab.open_now:
            LocalSchwab.open_now.remove(self)


def delivered(published: list, ticker: str) -> dict[str | None, OptionContract]:
    """Return the ticker's contracts in the chain the sweep published (read), by symbol.

    None is the one Schwab sent with no symbol.
    """
    return {
        ct.symbol: ct
        for topic, msg in published
        if topic == f"chain.{ticker}" and "contracts" in msg
        for ct in msg["contracts"]
    }
