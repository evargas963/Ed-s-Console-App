"""Ed's re-sign-in command (reauth_schwab.py), as he runs it, and the sign-in's callback URL.

Each of its three sign-ins runs whole against the local stand-in for Schwab's token host
(tests/schwab_rest_standin.py): the browser's (`python reauth_schwab.py`), the manual one
(`--manual`: the URL Schwab's sign-in ends on pasted at its prompt) and a pasted URL
(`--redirect-url`). schwab-py posts the code to Schwab's token host itself, through httpx, so the
command runs with httpx's own settings pointing at the stand-in (LocalSchwab.tunnel_env), and the
browser the sign-in opens is the test's (the BROWSER setting Python's webbrowser reads): both
INDUCED. A callback URL that names no port is refused with that reason, never a host or port filled
in; with no credentials, or a pasted URL with no code, nothing is sent.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pytest

import reauth_schwab
from feed import schwab_client as sc
from feed.schwab_client import complete_oauth_from_redirect_url, run_login_flow
from tests.schwab_rest_standin import REFRESHED, SCHWAB_HOST, TOKEN, LocalSchwab

pytestmark = pytest.mark.rail

REPO = Path(__file__).resolve().parent.parent

#: the sign-in's answer to a pasted URL that carries no code
NO_CODE = "Redirect URL missing OAuth code query parameter."
#: the code Schwab's sign-in returns to the callback URL (a stand-in)
CODE = "C0DE@schwab"
#: the browser the sign-in opens (INDUCED): it follows Schwab's sign-in to its end, the callback
#: URL with the code and the sign-in's own state, as Schwab redirects there. The callback server
#: is schwab-py's own, on a certificate it makes for itself, so that one is not checked.
_BROWSER = f"""
import ssl, sys, urllib.parse, urllib.request
asked = urllib.parse.parse_qs(urllib.parse.urlparse(sys.argv[1]).query)
back = asked["redirect_uri"][0] + "/?" + urllib.parse.urlencode(
    {{"code": {CODE!r}, "state": asked["state"][0]}}
)
own = ssl.create_default_context()
own.check_hostname, own.verify_mode = False, ssl.CERT_NONE
direct = urllib.request.ProxyHandler({{}})
urllib.request.build_opener(direct, urllib.request.HTTPSHandler(context=own)).open(back).read()
"""


def test_a_callback_url_with_no_port_is_refused_by_name(tmp_path):
    ok, why = run_login_flow("key", "secret", "https://127.0.0.1", str(tmp_path / "token.json"))
    assert ok is False
    assert "the callback URL names no host or no port: 'https://127.0.0.1'" in why
    assert not (tmp_path / "token.json").exists()


@pytest.mark.parametrize(
    ("pasted", "why"),
    [
        ("  ", "Redirect URL is empty."),
        ("https://127.0.0.1:8182/?state=s", NO_CODE),
        ("https://127.0.0.1:8182/?code=&state=s", NO_CODE),
    ],
    ids=["blank", "no code", "a blank code"],
)
def test_a_pasted_redirect_url_with_no_code_is_refused_before_schwab_is_asked(
    tmp_path, pasted, why
):
    """The URL Ed pastes to reauth_schwab.py: with no code, nothing is sent and nothing saved."""
    token = tmp_path / "token.json"
    assert complete_oauth_from_redirect_url(
        pasted,
        api_key="key",
        app_secret="secret",
        callback_url="https://127.0.0.1:8182",
        token_path=str(token),
    ) == (False, why)
    assert not token.exists()


#: settings a test's process does not take from the suite's: the offline mode, which takes the
#: credentials away as it is built to, and where httpx sends requests and whom it trusts
_NOT_INHERITED = {
    "ED_CI_OFFLINE",
    "HTTPS_PROXY",
    "HTTP_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
}


def _env(
    tmp_path, key: str = "LiveLookingKey", schwab: LocalSchwab | None = None
) -> dict[str, str]:
    """Return the settings `python reauth_schwab.py` runs with, its token file in `tmp_path`.

    The keys are no one's. With `schwab`, Schwab's token host is the stand-in (tunnel_env), the
    callback URL one on a port no other program holds, and the browser the test's (_BROWSER);
    without it, the paths it runs return before any request.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() not in _NOT_INHERITED}
    env |= {
        "SCHWAB_API_KEY": key,
        "SCHWAB_APP_SECRET": "LiveLookingSecret",
        "SCHWAB_TOKEN_PATH": str(tmp_path / "schwab_token.json"),
        "PYTHONUNBUFFERED": "1",
    }
    if schwab is not None:
        browser = tmp_path / "browser.py"
        browser.write_text(_BROWSER, encoding="utf-8")
        with socket.socket() as free:
            free.bind(("127.0.0.1", 0))
            port = free.getsockname()[1]
        env |= schwab.tunnel_env(tmp_path) | {
            "SCHWAB_CALLBACK_URL": f"https://127.0.0.1:{port}",
            "BROWSER": f'"{Path(sys.executable).as_posix()}" "{browser.as_posix()}" %s',
        }
    return env


def _reauth(
    tmp_path, *args: str, key: str = "LiveLookingKey", schwab: LocalSchwab | None = None
) -> subprocess.CompletedProcess:
    """`python reauth_schwab.py *args` as Ed runs it (_env)."""
    return subprocess.run(
        [sys.executable, "reauth_schwab.py", *args],
        cwd=REPO,
        env=_env(tmp_path, key, schwab),
        capture_output=True,
        text=True,
        timeout=120,
    )


def _reauth_pasting(tmp_path, schwab: LocalSchwab) -> tuple[int, str]:
    """`python reauth_schwab.py --manual` as Ed runs it: the URL Schwab's sign-in ends on pasted.

    At its prompt, Ed pastes the callback URL Schwab's sign-in redirected his browser to: the
    code (CODE) and the sign-in's own state, read from the link it printed. Returns its exit
    code and everything it printed.
    """
    env = _env(tmp_path, schwab=schwab)
    with subprocess.Popen(
        [sys.executable, "reauth_schwab.py", "--manual"],
        cwd=REPO,
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    ) as signing_in:
        printed = []
        while "/oauth/authorize?" not in (line := signing_in.stdout.readline()) and line:
            printed.append(line)
        state = parse_qs(urlparse(line.strip()).query)["state"][0]
        pasted = f"{env['SCHWAB_CALLBACK_URL']}/?code={CODE}&state={state}\n"
        rest, _ = signing_in.communicate(pasted, timeout=120)
    return signing_in.returncode, "".join(printed) + line + rest


def _saved(tmp_path) -> dict:
    """Return the sign-in the token file holds."""
    return json.loads((tmp_path / "schwab_token.json").read_text(encoding="utf-8"))


def test_reauth_with_no_credentials_says_what_to_set_and_asks_schwab_nothing(tmp_path):
    done = _reauth(tmp_path, key="")
    assert done.returncode == 1
    assert "No Schwab credentials: set SCHWAB_API_KEY and SCHWAB_APP_SECRET in .env" in done.stderr
    assert not (tmp_path / "schwab_token.json").exists()


def test_reauth_given_a_pasted_url_with_no_code_fails_and_saves_nothing(tmp_path):
    """The redirect-URL flow Ed runs when the browser's callback did not save the token."""
    done = _reauth(tmp_path, "--redirect-url", "https://127.0.0.1:8182/?state=s")
    assert done.returncode == 1
    assert f"Token path: {tmp_path / 'schwab_token.json'}" in done.stdout
    assert f"FAILURE: {NO_CODE}" in done.stdout
    assert not (tmp_path / "schwab_token.json").exists()


@pytest.mark.parametrize("refreshable", [True, False], ids=["refreshable", "no refresh token"])
def test_after_a_save_reauth_prints_what_the_token_holds_and_fails_one_it_cannot_refresh(
    tmp_path, capsys, refreshable
):
    """The validation reauth prints after a new sign-in is saved (no secret value shown)."""
    token = tmp_path / "schwab_token.json"
    saved = {"access_token": "a", "expires_at": 1, "scope": "api"}
    sc.write_token_file_atomically(
        str(token),
        {
            "creation_timestamp": 1,
            "token": {**saved, **({"refresh_token": "r"} if refreshable else {})},
        },
    )
    if refreshable:
        reauth_schwab._print_post_reauth_validation(str(token))
    else:
        with pytest.raises(SystemExit) as ended:
            reauth_schwab._print_post_reauth_validation(str(token))
        assert ended.value.code == 1
    shown = capsys.readouterr().out
    assert f"  refreshable:       {refreshable}" in shown
    assert "  scope:             'api'" in shown
    assert ("FAILURE: Token file has no usable refresh_token" in shown) is not refreshable
    assert '"a"' not in shown and "'a'" not in shown, "no secret value shown"


def test_reauth_removes_the_old_token_file_before_a_new_sign_in(tmp_path, capsys):
    token = tmp_path / "schwab_token.json"
    token.write_text("{}", encoding="utf-8")
    reauth_schwab._remove_old_token(str(token))
    assert not token.exists()
    assert "Removed existing token file." in capsys.readouterr().out


def test_an_old_token_file_that_cannot_be_removed_is_left_for_the_save(tmp_path, capsys):
    """One that cannot be removed is said, and the sign-in goes on: its save replaces it.

    INDUCED: the token path is a folder, which no file removal takes, as a file held or locked
    past the lock's wait is not taken.
    """
    held = tmp_path / "schwab_token.json"
    held.mkdir()
    reauth_schwab._remove_old_token(str(held))
    shown = capsys.readouterr().out
    assert "Could not remove old token: " in shown, shown
    assert "Continuing — login flow will overwrite it." in shown
    assert held.is_dir()


def _exchanged(schwab: LocalSchwab, tmp_path) -> None:
    """Check the sign-in reached Schwab's token host once, with the code, and saved its token.

    Through one tunnel to Schwab's host (as schwab-py names it), the code exchanged as OAuth's
    authorization code grant (RFC 6749 §4.1.3) for the callback URL, and the token the host
    answered saved whole.
    """
    assert schwab.tunnels == [f"{SCHWAB_HOST}:443"]
    [form] = schwab.asked(TOKEN)
    assert (form["grant_type"], form["code"]) == ("authorization_code", CODE)
    assert form["redirect_uri"].startswith("https://127.0.0.1:")
    assert _saved(tmp_path)["token"]["access_token"] == REFRESHED["access_token"]


def test_the_browsers_sign_in_saves_the_token_schwab_returns_for_its_code(tmp_path):
    """`python reauth_schwab.py`: the browser opens at Schwab's sign-in, which returns a code.

    The old token file is removed; schwab-py's callback server takes the code the browser
    brings back, and the code is exchanged at Schwab's token host: the token it answers is
    saved whole, what it holds printed, exit 0.
    """
    (tmp_path / "schwab_token.json").write_text("{}", encoding="utf-8")  # the old sign-in
    schwab = LocalSchwab()
    try:
        done = _reauth(tmp_path, schwab=schwab)
    finally:
        schwab.close()
    assert done.returncode == 0, done.stdout + done.stderr
    assert "Removed existing token file." in done.stdout
    assert "Opening browser for Schwab login (waiting for callback server)..." in done.stdout
    assert f"SUCCESS: Token written to {tmp_path / 'schwab_token.json'}" in done.stdout
    assert "  refreshable:       True" in done.stdout
    _exchanged(schwab, tmp_path)


def test_the_manual_sign_in_saves_the_token_for_the_url_pasted_at_its_prompt(tmp_path):
    """`python reauth_schwab.py --manual`: Ed opens the printed link and pastes where it ends.

    No callback server and no browser of its own: the URL Schwab's sign-in redirected to,
    pasted at the prompt, is exchanged at Schwab's token host, and its token saved whole.
    """
    schwab = LocalSchwab()
    try:
        code, printed = _reauth_pasting(tmp_path, schwab)
    finally:
        schwab.close()
    assert code == 0, printed
    assert "Using MANUAL flow" in printed and "Follow prompts to copy/paste URLs..." in printed
    assert f"SUCCESS: Token written to {tmp_path / 'schwab_token.json'}" in printed
    _exchanged(schwab, tmp_path)


@pytest.mark.parametrize("manual", [False, True], ids=["browser", "manual"])
def test_a_sign_in_schwab_refuses_fails_with_what_to_check_and_saves_nothing(tmp_path, manual):
    """Schwab's token host refuses the code: the sign-in fails with what to check, exit 1.

    Its refusal is printed as authlib reads Schwab's answer (REFUSED); after the browser's
    sign-in, what to check about the browser's certificate warning too. Nothing is saved.
    """
    schwab = LocalSchwab()
    schwab.token = "refuses"
    try:
        if manual:
            code, printed = _reauth_pasting(tmp_path, schwab)
        else:
            done = _reauth(tmp_path, schwab=schwab)
            code, printed = done.returncode, done.stdout + done.stderr
    finally:
        schwab.close()
    assert code == 1, printed
    assert "FAILURE: OAuth flow failed: unsupported_token_type: " in printed
    assert ("Did you click through the browser's certificate warning?" in printed) is not manual
    assert "Check that your Schwab app's callback URL exactly matches:" in printed
    assert not (tmp_path / "schwab_token.json").exists()
    assert len(schwab.asked(TOKEN)) == 1


@pytest.mark.parametrize("refused", [False, True], ids=["answered", "refused"])
def test_a_pasted_url_with_a_code_is_exchanged_at_schwabs_token_host(tmp_path, refused):
    """`--redirect-url`: the URL the browser ended on, pasted when its callback saved nothing.

    Its code is exchanged with the state it carries: the token Schwab answers is saved whole,
    exit 0; one Schwab refuses prints the refusal and what to run, exit 1, nothing saved.
    """
    schwab = LocalSchwab()
    if refused:
        schwab.token = "refuses"
    pasted = f"https://127.0.0.1:8182/?code={CODE}&state=s"
    try:
        done = _reauth(tmp_path, "--redirect-url", pasted, schwab=schwab)
    finally:
        schwab.close()
    assert done.returncode == (1 if refused else 0), done.stdout + done.stderr
    if refused:
        assert "FAILURE: OAuth token exchange failed: unsupported_token_type: " in done.stdout
        assert "python reauth_schwab.py --manual" in done.stdout
        assert not (tmp_path / "schwab_token.json").exists()
    else:
        assert f"SUCCESS: Token written to {tmp_path / 'schwab_token.json'}" in done.stdout
        _exchanged(schwab, tmp_path)
