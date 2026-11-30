"""The page's own files: each served for the browser to revalidate, and nothing outside them.

A plain StaticFiles mount sends no Cache-Control, so a browser may keep using an old file it
never asks for again (server._RevalidateStaticFiles says why); ETag and Last-Modified still make
an unchanged file a cheap 304 under no-cache. A path that climbs out of static/ is answered 404:
the program serves no file it was not asked to (AGENTS.md rule 18).
"""

from __future__ import annotations

import asyncio

import pytest
from starlette.testclient import TestClient

import server as srv
from tests.shared_helpers import until
from tests.test_live_push_channel_v1 import listener, program_web

#: the page's own files' cache headers: no Schwab value reaches them
pytestmark = pytest.mark.no_schwab_value


def test_static_js_response_forces_revalidation():
    """A page script is served with no-cache, and an unchanged one is a 304."""
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        r = client.get("/static/js/ed-gamma.js")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-cache", (
            "static assets must set Cache-Control: no-cache -- "
            f"got {r.headers.get('cache-control')!r}"
        )
        # revalidation must still work (a cheap 304) -- not a regression to no-store
        etag = r.headers.get("etag")
        assert etag
        r2 = client.get("/static/js/ed-gamma.js", headers={"If-None-Match": etag})
        assert r2.status_code == 304


def test_static_css_response_also_forces_revalidation():
    """A page stylesheet is served with no-cache too."""
    with TestClient(srv.app, base_url="http://127.0.0.1") as client:
        r = client.get("/static/css/ed-tokens.css")
        assert r.status_code == 200
        assert r.headers.get("cache-control") == "no-cache"


#: paths that climb out of static/ to server.py, beside it, as raw bytes may spell them
CLIMBS = ("/static/../server.py", "/static/js/../../server.py", "/static/..%2Fserver.py")


def test_a_path_that_climbs_out_of_static_is_not_served():
    """Each request is sent as raw bytes to the program's own web server (capture.PAGES).

    A client library tidies `..` out of a path before it sends it; a raw request is not tidied,
    so the server takes the path as written. A `..` that stays inside static/ still reaches the
    page's own file (200); each climb is answered 404, never with server.py's text.
    """
    inside = "/static/js/../js/ed-core.js"
    sock, _ = listener()
    web = program_web()

    async def get(path: str) -> bytes:
        reader, writer = await asyncio.open_connection(*sock.getsockname())
        request = f"GET {path} HTTP/1.1\r\nHost: 127.0.0.1\r\nConnection: close\r\n\r\n"
        writer.write(request.encode())
        answer = await reader.read()
        writer.close()
        return answer

    async def go() -> dict[str, bytes]:
        serving = asyncio.create_task(web.serve(sockets=[sock]))
        await until(lambda: web.started)
        answers = {p: await get(p) for p in (inside, *CLIMBS)}
        web.should_exit = True
        await serving
        return answers

    answers = asyncio.run(go())
    assert answers.pop(inside).startswith(b"HTTP/1.1 200 ")
    for path, answer in answers.items():
        assert answer.startswith(b"HTTP/1.1 404 "), (path, answer[:80])
        assert b"app.mount" not in answer, path
