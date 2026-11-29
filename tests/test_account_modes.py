"""
Edge cases of the account modes (shared / demo / personal Canvas OAuth), WebSocket admission and the chat queue.

The happy paths and the cross-student isolation live in test_concurrent_sessions.py; this file covers what can go
wrong: malformed configuration, hostile or broken Canvas responses, forged or replayed OAuth callbacks, bad
WebSocket input, and failures that must neither leak details to the browser nor leak a chat slot.
Run with `pytest tests` or `python tests/test_account_modes.py`.
"""

import asyncio
import json
import os
import socket
import sys
from contextlib import asynccontextmanager, suppress

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
import pytest  # noqa: E402
import websockets  # noqa: E402
from yarl import URL  # noqa: E402

from test_concurrent_sessions import FakeCanvas, configure_oauth, oauth_result, recv_until_final  # noqa: E402
import ws_server  # noqa: E402
import src.canvas_oauth as canvas_oauth  # noqa: E402
import src.canvas_sandbox as canvas_sandbox  # noqa: E402
from file_index_downloader import fetch_all_pages  # noqa: E402
from src.canvas_account import (  # noqa: E402
    DEFAULT_ACCOUNT_KEY, STUDENT_STORAGE_ROOT, CanvasAccount, CanvasSignInError, authenticate_canvas_account,
    personal_canvas_origin,
)
from src.canvas_oauth import COOKIE_NAME, CanvasOAuth  # noqa: E402
from src.tools.canvas_tools import CanvasListCourses  # noqa: E402

GENERIC_START_ERROR = "Canvas AI could not start a chat. Try again shortly."
GENERIC_REQUEST_ERROR = "Canvas AI could not complete this request. Try again shortly."
UNAVAILABLE = "Canvas sign-in is temporarily unavailable."
REJECTED = "Canvas rejected the access token."


# --- helpers -------------------------------------------------------------------------------------------------

@asynccontextmanager
async def http_app(*routes):
    """A throwaway local HTTP server; yields its base URL."""
    app = web.Application()
    for method, path, handler in routes:
        app.router.add_route(method, path, handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    try:
        yield f"http://127.0.0.1:{runner.addresses[0][1]}"
    finally:
        await runner.cleanup()


def closed_port_url() -> str:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return f"http://127.0.0.1:{port}"


@asynccontextmanager
async def ws_app(process_request=None):
    """Serve the real handler (as production does) and record any exception that escapes it."""
    errors = []

    async def handler(websocket):
        try:
            await ws_server.websocket_handler(websocket)
        except BaseException as exc:  # noqa: BLE001 - the test fails on anything escaping the handler
            errors.append(exc)
            raise

    async with ws_server.serve(handler, "127.0.0.1", 0, process_request=process_request) as server:
        yield f"127.0.0.1:{server.sockets[0].getsockname()[1]}", errors
    assert errors == [], errors


async def recv_json(sock, timeout=5):
    return json.loads(await asyncio.wait_for(sock.recv(), timeout))


async def verify(sock, **extra):
    await sock.send(json.dumps({"type": "verify", "token": "turnstile-test", **extra}))
    return await recv_until_final(sock, [])


async def accept_turnstile(token):
    return token == "turnstile-test"


@pytest.fixture
def server_env(monkeypatch):
    """A shared-mode server with fake Turnstile; slots must be empty again after every test."""
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 5)
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 10)
    monkeypatch.setattr(ws_server, "MAX_CONCURRENT_REQUESTS", None)
    monkeypatch.setattr(ws_server, "verify_turnstile_token", accept_turnstile)
    monkeypatch.setattr(ws_server, "canvas_oauth", None)
    monkeypatch.setenv("CANVAS_URL", "https://canvas.example.com")
    monkeypatch.setenv("CANVAS_ACCESS_TOKEN", "shared-token")
    yield monkeypatch
    assert not ws_server._active_chats and not ws_server._waiting_chats


# --- personal_canvas_origin ----------------------------------------------------------------------------------

@pytest.mark.parametrize("raw, origin", [
    ("https://canvas.example.edu", "https://canvas.example.edu"),
    ("https://canvas.example.edu/", "https://canvas.example.edu"),
    ("https://canvas.example.edu:8443/", "https://canvas.example.edu:8443"),
    ("http://localhost:3000", "http://localhost:3000"),
    ("http://127.0.0.1:8000/", "http://127.0.0.1:8000"),
])
def test_personal_canvas_origin_accepts_bare_origins(monkeypatch, raw, origin):
    monkeypatch.setenv("CANVAS_URL", raw)
    assert str(personal_canvas_origin()) == origin


@pytest.mark.parametrize("raw", [
    "",
    "canvas.example.edu",                      # no scheme
    "http://canvas.example.edu",               # plain HTTP off localhost
    "http://localhost.evil.example",           # only the exact local hosts may use HTTP
    "ftp://canvas.example.edu",
    "https://user:pass@canvas.example.edu",    # credentials in the URL
    "https://canvas.example.edu/sub/path",     # a path, not an origin
    "https://canvas.example.edu/?x=1",
    "https://canvas.example.edu/#frag",
])
def test_personal_canvas_origin_rejects_anything_else(monkeypatch, raw):
    monkeypatch.setenv("CANVAS_URL", raw)
    with pytest.raises(ValueError, match="CANVAS_URL"):
        personal_canvas_origin()


def test_personal_canvas_origin_requires_the_variable(monkeypatch):
    monkeypatch.delenv("CANVAS_URL", raising=False)
    with pytest.raises(ValueError):
        personal_canvas_origin()


# --- authenticate_canvas_account -----------------------------------------------------------------------------

@pytest.mark.parametrize("token", [None, 123, b"bytes", ["t"], "", "has space", "tab\t", "new\nline", "tök",
                                   "x" * 1025])
def test_malformed_tokens_are_refused_before_any_request(monkeypatch, token):
    monkeypatch.setenv("CANVAS_URL", closed_port_url())
    with pytest.raises(CanvasSignInError, match="Enter a valid Canvas access token"):
        asyncio.run(authenticate_canvas_account(token))


PROFILES = {
    # token -> (response factory, expected error or None for success)
    "ok": (lambda: web.json_response({"id": 7, "name": "Ada"}), None),
    "s401": (lambda: web.json_response({}, status=401), REJECTED),
    "s403": (lambda: web.json_response({}, status=403), REJECTED),
    "s404": (lambda: web.json_response({}, status=404), UNAVAILABLE),
    "s500": (lambda: web.json_response({}, status=500), UNAVAILABLE),
    "redirect": (lambda: web.HTTPFound("/elsewhere"), UNAVAILABLE),
    "html": (lambda: web.Response(text="<html>login</html>", content_type="text/html"), UNAVAILABLE),
    "badjson": (lambda: web.Response(text="{", content_type="application/json"), UNAVAILABLE),
    "null": (lambda: web.json_response(None), UNAVAILABLE),
    "list": (lambda: web.json_response([{"id": 7}]), UNAVAILABLE),
    "noid": (lambda: web.json_response({"name": "Ada"}), UNAVAILABLE),
    "strid": (lambda: web.json_response({"id": "7"}), UNAVAILABLE),
    "boolid": (lambda: web.json_response({"id": True}), UNAVAILABLE),
    "floatid": (lambda: web.json_response({"id": 7.0}), UNAVAILABLE),
    "zeroid": (lambda: web.json_response({"id": 0}), UNAVAILABLE),
    "negid": (lambda: web.json_response({"id": -7}), UNAVAILABLE),
}


def profile_routes(hits):
    async def profile(request):
        token = request.headers["Authorization"].removeprefix("Bearer ")
        hits.append((request.path, token, request.headers.get("Accept")))
        factory, _ = PROFILES.get(token, PROFILES["s401"])
        response = factory()
        if isinstance(response, web.HTTPException):
            raise response
        return response

    async def elsewhere(request):
        hits.append((request.path, None, None))
        return web.json_response({"id": 99})

    return [("GET", "/api/v1/users/self/profile", profile), ("GET", "/elsewhere", elsewhere)]


@pytest.mark.parametrize("token", sorted(PROFILES))
def test_profile_responses(monkeypatch, token):
    hits = []
    expected = PROFILES[token][1]

    async def run():
        async with http_app(*profile_routes(hits)) as url:
            monkeypatch.setenv("CANVAS_URL", url)
            if expected is None:
                return await authenticate_canvas_account(token), url
            with pytest.raises(CanvasSignInError) as info:
                await authenticate_canvas_account(token)
            assert str(info.value) == expected
            return None, url

    account, url = asyncio.run(run())
    assert hits == [("/api/v1/users/self/profile", token, "application/json")], "one request, redirects not followed"
    if account is not None:
        assert account.url == url and account.token == "ok"
        assert account.key.startswith("canvas-")
        assert account.storage_root.parent == STUDENT_STORAGE_ROOT
        assert account.key != DEFAULT_ACCOUNT_KEY


def test_a_rejection_error_never_carries_the_token(monkeypatch):
    async def run():
        async with http_app(*profile_routes([])) as url:
            monkeypatch.setenv("CANVAS_URL", url)
            with pytest.raises(CanvasSignInError) as info:
                await authenticate_canvas_account("s500")
            assert "s500" not in str(info.value) and "s500" not in repr(info.value)

    asyncio.run(run())


def test_the_longest_allowed_token_is_accepted(monkeypatch):
    longest = "k" * 1024
    PROFILES_LONG = {longest: web.json_response({"id": 3})}

    async def profile(request):
        token = request.headers["Authorization"].removeprefix("Bearer ")
        return PROFILES_LONG.get(token) or web.json_response({}, status=401)

    async def run():
        async with http_app(("GET", "/api/v1/users/self/profile", profile)) as url:
            monkeypatch.setenv("CANVAS_URL", url)
            return await authenticate_canvas_account(longest)

    assert asyncio.run(run()).token == longest


def test_unreachable_canvas_is_reported_as_unavailable(monkeypatch):
    monkeypatch.setenv("CANVAS_URL", closed_port_url())
    with pytest.raises(CanvasSignInError, match="temporarily unavailable"):
        asyncio.run(authenticate_canvas_account("ok"))


def test_identity_is_stable_per_user_and_scoped_by_instance(monkeypatch):
    ids = {"user-a": 1, "user-a-again": 1, "user-b": 2}

    async def profile(request):
        return web.json_response({"id": ids[request.headers["Authorization"].removeprefix("Bearer ")]})

    async def run():
        route = ("GET", "/api/v1/users/self/profile", profile)
        async with http_app(route) as first, http_app(route) as second:
            monkeypatch.setenv("CANVAS_URL", first)
            a = await authenticate_canvas_account("user-a")
            a_again = await authenticate_canvas_account("user-a-again")  # a new token for the same user
            b = await authenticate_canvas_account("user-b")
            monkeypatch.setenv("CANVAS_URL", second)
            a_elsewhere = await authenticate_canvas_account("user-a")  # same user id, another Canvas instance
        return a, a_again, b, a_elsewhere

    a, a_again, b, a_elsewhere = asyncio.run(run())
    assert a.key == a_again.key, "storage follows the Canvas user, not the token"
    assert len({a.key, b.key, a_elsewhere.key}) == 3
    assert a.storage_root == a_again.storage_root != b.storage_root
    assert all("user-a" not in account.key for account in (a, a_again, a_elsewhere))
    assert "user-a" not in repr(a), "the token is kept out of the repr"


# --- CanvasOAuth configuration -------------------------------------------------------------------------------

OAUTH_ENV = {
    "CANVAS_URL": "https://canvas.example.edu",
    "CANVAS_OAUTH_CLIENT_ID": "client",
    "CANVAS_OAUTH_CLIENT_SECRET": "secret",
    "CANVAS_OAUTH_CALLBACK_URL": "https://socket.example.test/oauth/callback",
    "CANVAS_OAUTH_RETURN_URL": "https://app.example.test/canvas/",
}


def set_oauth_env(monkeypatch, **overrides):
    monkeypatch.delenv("CANVAS_OAUTH_SCOPE", raising=False)
    for name, value in {**OAUTH_ENV, **overrides}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


def test_oauth_configuration_accepts_a_valid_setup(monkeypatch):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])
    assert str(oauth.canvas) == "https://canvas.example.edu"
    assert str(oauth.callback) == OAUTH_ENV["CANVAS_OAUTH_CALLBACK_URL"]


@pytest.mark.parametrize("overrides", [
    {"CANVAS_OAUTH_CLIENT_ID": None},
    {"CANVAS_OAUTH_CLIENT_ID": "   "},
    {"CANVAS_OAUTH_CLIENT_SECRET": None},
    {"CANVAS_OAUTH_CLIENT_SECRET": ""},
    {"CANVAS_OAUTH_CALLBACK_URL": None},
    {"CANVAS_OAUTH_CALLBACK_URL": "http://socket.example.test/oauth/callback"},
    {"CANVAS_OAUTH_CALLBACK_URL": "https://socket.example.test/callback"},
    {"CANVAS_OAUTH_CALLBACK_URL": "https://socket.example.test/oauth/callback?x=1"},
    {"CANVAS_OAUTH_CALLBACK_URL": "https://socket.example.test/oauth/callback#x"},
    {"CANVAS_OAUTH_CALLBACK_URL": "https://u:p@socket.example.test/oauth/callback"},
    {"CANVAS_OAUTH_RETURN_URL": None},
    {"CANVAS_OAUTH_RETURN_URL": "http://app.example.test/canvas/"},
    {"CANVAS_OAUTH_RETURN_URL": "https://evil.example.test/canvas/"},   # not an allowed WebSocket origin
    {"CANVAS_OAUTH_RETURN_URL": "https://app.example.test:8443/canvas/"},  # another port is another origin
    {"CANVAS_URL": "http://canvas.example.edu"},
])
def test_oauth_configuration_rejects_unsafe_setups(monkeypatch, overrides):
    set_oauth_env(monkeypatch, **overrides)
    with pytest.raises(ValueError):
        CanvasOAuth(["https://app.example.test"])


# --- CanvasOAuth HTTP endpoints ------------------------------------------------------------------------------

async def start_sign_in(oauth, target="/oauth/start"):
    status, headers, body = await oauth.process_request(target, {})
    headers = dict(headers)
    assert status == 303 and body == b""
    return URL(headers["Location"]), headers


async def finish_sign_in(oauth, query, cookie):
    target = str(URL("/oauth/callback").with_query(query))
    status, headers, body = await oauth.process_request(target, {"Cookie": cookie} if cookie is not None else {})
    headers = dict(headers)
    assert status == 303 and body == b""
    assert headers["Cache-Control"] == "no-store" and headers["Referrer-Policy"] == "no-referrer"
    assert headers["Set-Cookie"] == f"{COOKIE_NAME}=; Max-Age=0; Path=/; Secure; HttpOnly; SameSite=Lax", \
        "the state cookie is cleared whatever the outcome"
    return URL(headers["Location"])


FAILED = URL("https://app.example.test/canvas/#canvas_sign_in=failed")


@pytest.mark.parametrize("target", ["/", "/socket", "/oauth", "/oauth/startx", "/oauth/callback/x", "/OAUTH/START"])
def test_other_paths_are_left_to_the_websocket_handshake(monkeypatch, target):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])
    assert asyncio.run(oauth.process_request(target, {})) is None


def test_start_redirects_to_canvas_with_a_fresh_state(monkeypatch):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])

    async def run():
        return [await start_sign_in(oauth), await start_sign_in(oauth, "/oauth/start?next=https://evil.test")]

    (first, first_headers), (second, _) = asyncio.run(run())
    assert first.origin() == URL("https://canvas.example.edu") and first.path == "/login/oauth2/auth"
    assert dict(first.query) == {"client_id": "client", "response_type": "code",
                                 "redirect_uri": OAUTH_ENV["CANVAS_OAUTH_CALLBACK_URL"], "state": first.query["state"]}
    assert "scope" not in first.query, "no scope parameter unless one is configured"
    assert len(first.query["state"]) == 43 and first.query["state"] != second.query["state"]
    assert "evil" not in str(second), "query parameters on /oauth/start are ignored"
    assert first_headers["Set-Cookie"] == (f"{COOKIE_NAME}={first.query['state']}; Max-Age={canvas_oauth.TICKET_TTL}; "
                                           "Path=/; Secure; HttpOnly; SameSite=Lax")
    assert first_headers["Cache-Control"] == "no-store" and first_headers["Referrer-Policy"] == "no-referrer"


def test_start_includes_a_configured_scope(monkeypatch):
    set_oauth_env(monkeypatch)
    monkeypatch.setenv("CANVAS_OAUTH_SCOPE", "  url:GET|/api/v1/courses url:GET|/api/v1/users/:id  ")
    oauth = CanvasOAuth(["https://app.example.test"])
    location, _ = asyncio.run(start_sign_in(oauth))
    assert location.query["scope"] == "url:GET|/api/v1/courses url:GET|/api/v1/users/:id"


def forged_callbacks(state):
    cookie = f"{COOKIE_NAME}={state}"
    return {
        "no code": ({"state": state}, cookie),
        "empty code": ({"code": "", "state": state}, cookie),
        "no state": ({"code": "alice"}, cookie),
        "short state": ({"code": "alice", "state": state[:-1]}, f"{COOKIE_NAME}={state[:-1]}"),
        "long state": ({"code": "alice", "state": state + "A"}, f"{COOKIE_NAME}={state}A"),
        "non-ascii state": ({"code": "alice", "state": "é" * 43}, f"{COOKIE_NAME}={'é' * 43}"),
        "no cookie": ({"code": "alice", "state": state}, None),
        "empty cookie header": ({"code": "alice", "state": state}, ""),
        "another cookie only": ({"code": "alice", "state": state}, f"other={state}"),
        "unprefixed name": ({"code": "alice", "state": state}, f"canvas-oauth={state}"),
        "mismatched state": ({"code": "alice", "state": "B" * 43}, cookie),
        "cleared cookie": ({"code": "alice", "state": state}, f"{COOKIE_NAME}="),
    }


@pytest.mark.parametrize("case", sorted(forged_callbacks("x" * 43)))
def test_forged_callbacks_fail_without_contacting_canvas(monkeypatch, case):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])
    exchanged = []

    async def exchange(code):
        exchanged.append(code)
        raise AssertionError("a forged callback must not reach Canvas")

    monkeypatch.setattr(oauth, "_exchange", exchange)

    async def run():
        location, _ = await start_sign_in(oauth)
        query, cookie = forged_callbacks(location.query["state"])[case]
        return await finish_sign_in(oauth, query, cookie)

    assert asyncio.run(run()) == FAILED
    assert exchanged == [] and oauth._tickets == {}


@pytest.mark.parametrize("cookie_header", [
    "{state}; theme=dark",                       # ours first
    "theme=dark; {state}",
    'prefs={{"a":1}}; {state}',                  # a JSON-valued cookie set by another app on the parent domain
    "consent=yes no; {state}",                   # a cookie value with a space
    "flag; {state}",                             # a cookie without a value
    "{state}; broken=\"unterminated",
])
def test_the_state_cookie_is_found_among_other_cookies(monkeypatch, cookie_header):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])
    exchanged = []

    async def exchange(code):
        exchanged.append(code)
        return CanvasAccount(key="canvas-x", url="https://canvas.example.edu", token="t")

    monkeypatch.setattr(oauth, "_exchange", exchange)

    async def run():
        location, _ = await start_sign_in(oauth)
        state = location.query["state"]
        header = cookie_header.format(state=f"{COOKIE_NAME}={state}")
        return await finish_sign_in(oauth, {"code": "alice", "state": state}, header)

    location = asyncio.run(run())
    assert location.fragment.startswith("canvas_ticket="), location
    assert exchanged == ["alice"]


TOKEN_RESPONSES = {
    "s400": lambda: web.json_response({"error": "invalid_grant"}, status=400),
    "s500": lambda: web.json_response({}, status=500),
    "redirect": lambda: web.HTTPFound("/login/oauth2/token/elsewhere"),
    "html": lambda: web.Response(text="<html/>", content_type="text/html"),
    "badjson": lambda: web.Response(text="{", content_type="application/json"),
    "list": lambda: web.json_response([{"access_token": "ok"}]),
    "missing": lambda: web.json_response({"token_type": "Bearer"}),
    "nonstring": lambda: web.json_response({"access_token": 12345}),
    "rejected": lambda: web.json_response({"access_token": "s401"}),   # Canvas refuses the issued token
    "noprofile": lambda: web.json_response({"access_token": "noid"}),  # profile carries no user id
}


def oauth_canvas_routes(posts):
    async def token(request):
        data = await request.post()
        posts.append(dict(data))
        if data["code"] == "good":
            return web.json_response({"access_token": "ok"})
        response = TOKEN_RESPONSES[data["code"]]()
        if isinstance(response, web.HTTPException):
            raise response
        return response

    return [("POST", "/login/oauth2/token", token), *profile_routes([])]


@pytest.mark.parametrize("code", sorted(TOKEN_RESPONSES))
def test_canvas_failures_during_the_exchange_fail_the_sign_in(monkeypatch, code):
    posts = []

    async def run():
        async with http_app(*oauth_canvas_routes(posts)) as url:
            set_oauth_env(monkeypatch, CANVAS_URL=url)
            oauth = CanvasOAuth(["https://app.example.test"])
            location, _ = await start_sign_in(oauth)
            state = location.query["state"]
            result = await finish_sign_in(oauth, {"code": code, "state": state}, f"{COOKIE_NAME}={state}")
            return oauth, result

    oauth, result = asyncio.run(run())
    assert result == FAILED and oauth._tickets == {}
    assert posts == [{"grant_type": "authorization_code", "client_id": "client", "client_secret": "secret",
                      "redirect_uri": OAUTH_ENV["CANVAS_OAUTH_CALLBACK_URL"], "code": code}]


def test_unreachable_canvas_fails_the_sign_in(monkeypatch):
    set_oauth_env(monkeypatch, CANVAS_URL=closed_port_url())
    oauth = CanvasOAuth(["https://app.example.test"])

    async def run():
        location, _ = await start_sign_in(oauth)
        state = location.query["state"]
        return await finish_sign_in(oauth, {"code": "good", "state": state}, f"{COOKIE_NAME}={state}")

    assert asyncio.run(run()) == FAILED and oauth._tickets == {}


async def signed_in_ticket(oauth):
    location, _ = await start_sign_in(oauth)
    state = location.query["state"]
    result = await finish_sign_in(oauth, {"code": "good", "state": state}, f"{COOKIE_NAME}={state}")
    return result.fragment.removeprefix("canvas_ticket=") if result.fragment.startswith("canvas_ticket=") else None


@pytest.mark.parametrize("ticket", [None, 123, ["t"], {"t": 1}, "", "not-a-ticket"])
def test_tickets_must_be_issued_strings(monkeypatch, ticket):
    set_oauth_env(monkeypatch)
    oauth = CanvasOAuth(["https://app.example.test"])
    with pytest.raises(CanvasSignInError, match="Sign in again"):
        oauth.take_ticket(ticket)


def test_tickets_are_single_use_and_carry_no_token(monkeypatch):
    async def run():
        async with http_app(*oauth_canvas_routes([])) as url:
            set_oauth_env(monkeypatch, CANVAS_URL=url)
            oauth = CanvasOAuth(["https://app.example.test"])
            first, second = await signed_in_ticket(oauth), await signed_in_ticket(oauth)
            return oauth, first, second

    oauth, first, second = asyncio.run(run())
    assert first and second and first != second and len(first) == 43
    account = oauth.take_ticket(first)
    assert account.token == "ok" and account.key.startswith("canvas-")
    with pytest.raises(CanvasSignInError):
        oauth.take_ticket(first)
    assert oauth.take_ticket(second) == account, "two sign-ins by one user map to the same account"


def test_tickets_expire_after_their_ttl(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(canvas_oauth.time, "monotonic", lambda: clock[0])

    async def run():
        async with http_app(*oauth_canvas_routes([])) as url:
            set_oauth_env(monkeypatch, CANVAS_URL=url)
            oauth = CanvasOAuth(["https://app.example.test"])
            return oauth, await signed_in_ticket(oauth), await signed_in_ticket(oauth)

    oauth, early, late = asyncio.run(run())
    clock[0] += canvas_oauth.TICKET_TTL - 0.001
    assert oauth.take_ticket(early).token == "ok", "still valid just before the TTL"
    clock[0] += 0.001
    with pytest.raises(CanvasSignInError):
        oauth.take_ticket(late)  # expired exactly at the TTL
    assert oauth._tickets == {}


def test_unredeemed_tickets_are_dropped_by_the_timer(monkeypatch):
    monkeypatch.setattr(canvas_oauth, "TICKET_TTL", 0.05)

    async def run():
        async with http_app(*oauth_canvas_routes([])) as url:
            set_oauth_env(monkeypatch, CANVAS_URL=url)
            oauth = CanvasOAuth(["https://app.example.test"])
            assert await signed_in_ticket(oauth)
            assert len(oauth._tickets) == 1
            await asyncio.sleep(0.2)
            return oauth

    assert asyncio.run(run())._tickets == {}


def test_pending_tickets_are_capped(monkeypatch):
    monkeypatch.setattr(canvas_oauth, "MAX_PENDING_TICKETS", 2)

    async def run():
        async with http_app(*oauth_canvas_routes([])) as url:
            set_oauth_env(monkeypatch, CANVAS_URL=url)
            oauth = CanvasOAuth(["https://app.example.test"])
            first, second, refused = [await signed_in_ticket(oauth) for _ in range(3)]
            assert first and second and refused is None, "a full ticket table fails the sign-in instead of growing"
            oauth.take_ticket(first)
            again = await signed_in_ticket(oauth)
            assert again, "redeeming a ticket frees its place"
            return oauth

    assert len(asyncio.run(run())._tickets) == 2


# --- WebSocket admission --------------------------------------------------------------------------------------

def test_bad_verification_messages_are_refused_without_a_chat(server_env):
    started = []
    server_env.setattr(ws_server, "AGENT_FACTORY", started.append)
    refused = [
        "not json",
        "[]",
        "null",
        '"verify"',
        json.dumps({"type": "chat", "query": "hi"}),
        json.dumps({"type": "verify"}),
        json.dumps({"type": "verify", "token": "wrong"}),
        json.dumps({"type": "verify", "token": ["turnstile-test"]}),
        json.dumps({"type": "verify", "token": "turnstile-test", "pad": "x" * 4096}),  # oversized
    ]

    async def run():
        async with ws_app() as (address, _):
            for raw in refused:
                async with websockets.connect(f"ws://{address}") as sock:
                    await sock.send(raw)
                    frame = await recv_json(sock)
                    assert frame == {"status": "verification_error", "error": "Verification failed. Please try again."}, raw
                    await sock.wait_closed()
                    assert sock.close_code == 1008, raw

    asyncio.run(run())
    assert started == []


def test_turnstile_rejects_unusable_tokens_without_calling_cloudflare(monkeypatch):
    monkeypatch.setenv("TURNSTILE_SECRET", "secret")
    monkeypatch.setenv("TURNSTILE_HOSTNAMES", "app.example.test")

    class NoNetwork:
        def __init__(self, *args, **kwargs):
            raise AssertionError("no request for an unusable token")

    monkeypatch.setattr(ws_server.aiohttp, "ClientSession", NoNetwork)
    for token in (None, 1, "", "   ", "x" * 2049):
        assert asyncio.run(ws_server.verify_turnstile_token(token)) is False
    monkeypatch.setenv("TURNSTILE_SECRET", "")
    assert asyncio.run(ws_server.verify_turnstile_token("token")) is False
    monkeypatch.setenv("TURNSTILE_SECRET", "secret")
    monkeypatch.setenv("TURNSTILE_HOSTNAMES", " , ")
    assert asyncio.run(ws_server.verify_turnstile_token("token")) is False


def test_leaving_before_or_during_verification_is_quiet(server_env):
    async def slow_verify(token):
        await asyncio.sleep(0.2)
        return True

    async def run():
        async with ws_app() as (address, _):
            async with websockets.connect(f"ws://{address}"):
                pass  # closes without ever verifying
            server_env.setattr(ws_server, "verify_turnstile_token", slow_verify)
            sock = await websockets.connect(f"ws://{address}")
            await sock.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
            await sock.close()  # gone while Turnstile is still being checked
            await asyncio.sleep(0.4)

    server_env.setattr(ws_server, "AGENT_FACTORY", lambda account: object())
    asyncio.run(run())


@pytest.mark.parametrize("mode", ["personal-without-oauth", "demo-without-sandbox", "shared-without-credentials"])
def test_account_failures_close_with_a_generic_error(server_env, mode):
    started = []
    server_env.setattr(ws_server, "AGENT_FACTORY", started.append)
    if mode == "personal-without-oauth":
        server_env.setattr(ws_server, "ACCOUNT_MODE", "personal")
    elif mode == "demo-without-sandbox":
        server_env.setattr(ws_server, "ACCOUNT_MODE", "demo")
        server_env.setattr(ws_server.canvas_sandbox, "active_url", lambda: None)
    else:
        server_env.delenv("CANVAS_ACCESS_TOKEN")

    async def run():
        async with ws_app() as (address, _):
            async with websockets.connect(f"ws://{address}") as sock:
                assert await verify(sock, canvas_ticket="x") == {"status": "connection_error", "error": GENERIC_START_ERROR}
                await sock.wait_closed()
                assert sock.close_code == 1011

    asyncio.run(run())
    assert started == []


def test_demo_uses_only_the_running_sandbox(server_env):
    server_env.setattr(ws_server, "ACCOUNT_MODE", "demo")
    server_env.setenv("CANVAS_URL", "http://127.0.0.1:9/")
    server_env.setenv("CANVAS_ACCESS_TOKEN", "sandbox-abc")
    # The environment still points at the sandbox's old port: refuse rather than call whatever answers there
    server_env.setattr(ws_server.canvas_sandbox, "active_url", lambda: "http://127.0.0.1:10")
    with pytest.raises(RuntimeError, match="demo sandbox is unavailable"):
        asyncio.run(ws_server.resolve_account({}))
    server_env.setattr(ws_server.canvas_sandbox, "active_url", lambda: "http://127.0.0.1:9")
    account = asyncio.run(ws_server.resolve_account({"canvas_ticket": "ignored"}))
    assert (account.key, account.url, account.token) == ("demo", "http://127.0.0.1:9/", "sandbox-abc")


def test_shared_mode_ignores_any_ticket(server_env):
    account = asyncio.run(ws_server.resolve_account({"canvas_ticket": "anything"}))
    assert account == CanvasAccount(key=DEFAULT_ACCOUNT_KEY, url="https://canvas.example.com", token="shared-token")


def test_agent_start_failure_hides_details_and_frees_the_slot(server_env):
    server_env.setattr(ws_server, "MAX_CONVERSATIONS", 1)
    calls = []

    def factory(account):
        calls.append(account)
        if len(calls) == 2:
            raise RuntimeError("model misconfigured: OPENAI_API_KEY=sk-live-secret")
        return object()

    server_env.setattr(ws_server, "AGENT_FACTORY", factory)

    async def run():
        async with ws_app() as (address, _):
            url = f"ws://{address}"
            async with (websockets.connect(url) as active, websockets.connect(url) as failing,
                        websockets.connect(url) as after):
                assert await verify(active) == {"status": "verified"}
                assert (await verify(failing))["status"] == "queued"
                assert (await verify(after))["position"] == 2
                await active.close()
                frame = await recv_until_final(failing, [])
                assert frame == {"status": "connection_error", "error": GENERIC_START_ERROR}
                assert "sk-live" not in json.dumps(frame)
                await failing.wait_closed()
                assert failing.close_code == 1011
                frames = [await recv_until_final(after, [])]
                while frames[-1] != {"status": "verified"}:
                    frames.append(await recv_until_final(after, []))
                assert all(f["status"] == "queued" and f["position"] == 1 for f in frames[:-1]), frames

    asyncio.run(run())
    assert len(calls) == 3


def test_malformed_chat_messages_keep_the_conversation_open(server_env):
    server_env.setattr(ws_server, "AGENT_FACTORY", lambda account: object())
    handled = []

    async def handle(conversation, message, send):
        handled.append(message)
        return {"echo": message}

    server_env.setattr(ws_server, "handle_message", handle)

    async def run():
        async with ws_app() as (address, _):
            async with websockets.connect(f"ws://{address}") as sock:
                assert await verify(sock) == {"status": "verified"}
                for raw in ("not json", "[]", "[1, 2]", "42", '"text"', "null", "true", "{", ""):
                    await sock.send(raw)
                    assert await recv_json(sock) == {"error": "Invalid JSON payload."}, raw
                await sock.send(json.dumps({"type": "chat", "query": "still here?"}))
                assert await recv_json(sock) == {"echo": {"type": "chat", "query": "still here?"}}

    asyncio.run(run())
    assert handled == [{"type": "chat", "query": "still here?"}]


def test_request_failure_hides_details_and_clears_the_pending_selection(server_env):
    server_env.setattr(ws_server, "AGENT_FACTORY", lambda account: object())
    seen_pending = []

    async def handle(conversation, message, send):
        if message["type"] == "boom":
            conversation.pending_courses = [{"id": 1}]
            raise RuntimeError("Canvas token alice-token rejected at https://internal.example")
        seen_pending.append(conversation.pending_courses)
        return {"ok": True}

    server_env.setattr(ws_server, "handle_message", handle)

    async def run():
        async with ws_app() as (address, _):
            async with websockets.connect(f"ws://{address}") as sock:
                assert await verify(sock) == {"status": "verified"}
                await sock.send(json.dumps({"type": "boom"}))
                assert await recv_json(sock) == {"error": GENERIC_REQUEST_ERROR}
                await sock.send(json.dumps({"type": "next"}))
                assert await recv_json(sock) == {"ok": True}

    asyncio.run(run())
    assert seen_pending == [None]


def test_messages_are_answered_strictly_in_order(server_env):
    server_env.setattr(ws_server, "AGENT_FACTORY", lambda account: object())

    async def handle(conversation, message, send):
        await asyncio.sleep(0.05 if message["n"] == 0 else 0)
        return {"n": message["n"]}

    server_env.setattr(ws_server, "handle_message", handle)

    async def run():
        async with ws_app() as (address, _):
            async with websockets.connect(f"ws://{address}") as sock:
                assert await verify(sock) == {"status": "verified"}
                for n in range(3):
                    await sock.send(json.dumps({"type": "chat", "n": n}))
                return [await recv_json(sock) for _ in range(3)]

    assert asyncio.run(run()) == [{"n": 0}, {"n": 1}, {"n": 2}]


def test_closing_a_queued_tab_releases_its_place_immediately(server_env):
    server_env.setattr(ws_server, "MAX_CONVERSATIONS", 1)
    server_env.setattr(ws_server, "AGENT_FACTORY", lambda account: object())

    async def run():
        async with ws_app() as (address, _):
            url = f"ws://{address}"
            async with websockets.connect(url) as active:
                assert await verify(active) == {"status": "verified"}
                for _ in range(3):  # tabs opened and closed while in line
                    async with websockets.connect(url) as queued:
                        assert (await verify(queued))["status"] == "queued"
                await asyncio.sleep(0.1)
                assert list(ws_server._waiting_chats) == []
                async with websockets.connect(url) as late:
                    assert (await verify(late))["position"] == 1, "earlier leavers don't hold places"

    asyncio.run(run())


# --- personal mode end to end ---------------------------------------------------------------------------------

def test_personal_tickets_are_redeemed_before_queueing(monkeypatch):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "personal")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 1)
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 10)
    monkeypatch.setattr(ws_server, "verify_turnstile_token", accept_turnstile)
    accounts = []
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", lambda account: accounts.append(account) or object())

    async def run():
        canvas = FakeCanvas()
        await canvas.start()
        oauth = configure_oauth(monkeypatch, canvas.url)
        try:
            async with ws_app(oauth.process_request) as (address, _):
                url, http = f"ws://{address}", f"http://{address}"

                async def ticket(code):
                    return (await oauth_result(http, code)).fragment.removeprefix("canvas_ticket=")

                alice_ticket, bob_ticket = await ticket("alice"), await ticket("bob")

                # A failed Turnstile check doesn't spend the ticket: the student may retry with it
                async with websockets.connect(url) as sock:
                    await sock.send(json.dumps({"type": "verify", "token": "wrong", "canvas_ticket": alice_ticket}))
                    assert (await recv_json(sock))["status"] == "verification_error"
                async with websockets.connect(url) as alice:
                    assert await verify(alice, canvas_ticket=alice_ticket) == {"status": "verified"}

                    # While the only slot is taken, a bad ticket is refused at once rather than queued
                    for bad in (alice_ticket, "forged", ["list"], {"x": 1}, 5):
                        async with websockets.connect(url) as sock:
                            assert (await verify(sock, canvas_ticket=bad))["status"] == "sign_in_error", bad
                            await sock.wait_closed()
                            assert sock.close_code == 1008
                    assert not ws_server._waiting_chats

                    # A valid ticket is spent before the wait; leaving the line doesn't give it back
                    async with websockets.connect(url) as bob:
                        assert (await verify(bob, canvas_ticket=bob_ticket))["status"] == "queued"
                    async with websockets.connect(url) as bob_again:
                        assert (await verify(bob_again, canvas_ticket=bob_ticket))["status"] == "sign_in_error"
        finally:
            await canvas.stop()

    asyncio.run(run())
    assert [account.token for account in accounts] == ["alice-token"]
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_personal_oauth_endpoints_coexist_with_the_websocket(monkeypatch):
    """Plain HTTP requests to other paths still get the normal 'upgrade required' answer."""
    async def run():
        canvas = FakeCanvas()
        await canvas.start()
        oauth = configure_oauth(monkeypatch, canvas.url)
        try:
            async with ws_app(oauth.process_request) as (address, _):
                async with aiohttp.ClientSession() as session:
                    async with session.get(f"http://{address}/anything", allow_redirects=False) as response:
                        assert response.status == 426
        finally:
            await canvas.stop()

    asyncio.run(run())


# --- request slots --------------------------------------------------------------------------------------------

def test_a_request_cancelled_in_line_never_starts(monkeypatch):
    monkeypatch.setattr(ws_server, "MAX_CONCURRENT_REQUESTS", 1)
    created = []

    async def run():
        release = asyncio.Event()

        async def first():
            created.append("first")
            await release.wait()
            return {"n": 1}

        def second():
            created.append("second")
            return asyncio.sleep(0, {"n": 2})

        holder = asyncio.create_task(ws_server._run_request(first))
        await asyncio.sleep(0)
        queued = asyncio.create_task(ws_server._run_request(second))
        await asyncio.sleep(0.02)
        queued.cancel()
        with suppress(asyncio.CancelledError):
            await queued
        release.set()
        assert await holder == {"n": 1}

        async def boom():
            raise ValueError("fails inside the slot")

        with pytest.raises(ValueError):
            await ws_server._run_request(boom)
        # Neither the cancellation nor the failure leaked the only slot
        return await asyncio.wait_for(ws_server._run_request(lambda: asyncio.sleep(0, {"n": 3})), 1)

    assert asyncio.run(run()) == {"n": 3}
    assert created == ["first"], "the cancelled request's coroutine was never created"


def test_requests_run_directly_without_a_limit(monkeypatch):
    monkeypatch.setattr(ws_server, "MAX_CONCURRENT_REQUESTS", None)

    async def run():
        release = asyncio.Event()

        async def wait():
            await release.wait()
            return {"waited": True}

        waiting = [asyncio.create_task(ws_server._run_request(wait)) for _ in range(5)]
        await asyncio.sleep(0.02)
        release.set()
        return await asyncio.gather(*waiting)

    assert asyncio.run(run()) == [{"waited": True}] * 5


# --- server startup --------------------------------------------------------------------------------------------

class Served(Exception):
    pass


@pytest.fixture
def startup(monkeypatch):
    """run_server up to the point it would listen; records what it would listen with."""
    record = {}

    def fake_serve(handler, host, port, **kwargs):
        record.update(kwargs, handler=handler)
        raise Served

    async def fake_sandbox_start(*args, **kwargs):
        record["sandbox_start"] = kwargs
        return record.get("sandbox_url")

    monkeypatch.setattr(ws_server, "WSS_ENABLED", False)
    monkeypatch.setattr(ws_server, "serve", fake_serve)
    monkeypatch.setattr(ws_server.canvas_sandbox, "start", fake_sandbox_start)
    monkeypatch.delenv("CANVAS_WS_ORIGINS", raising=False)
    monkeypatch.delenv("CANVAS_SANDBOX", raising=False)
    monkeypatch.setattr(ws_server, "canvas_oauth", None)
    return monkeypatch, record


def run_startup():
    with pytest.raises(Served):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))


def test_shared_mode_starts_without_oauth(startup):
    monkeypatch, record = startup
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    run_startup()
    assert record["origins"] == ["https://markso.ng"] and record["process_request"] is None
    assert record["sandbox_start"] == {}, "shared mode may capture a sandbox"
    assert ws_server.canvas_oauth is None


def test_allowed_origins_are_trimmed(startup):
    monkeypatch, record = startup
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    monkeypatch.setenv("CANVAS_WS_ORIGINS", " https://a.example , ,https://b.example:8443,, ")
    run_startup()
    assert record["origins"] == ["https://a.example", "https://b.example:8443"]


def test_demo_mode_never_captures(startup):
    monkeypatch, record = startup
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "demo")
    with pytest.raises(RuntimeError, match="requires CANVAS_SANDBOX=yes"):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))
    assert record["sandbox_start"] == {"allow_capture": False}
    record["sandbox_url"] = "http://127.0.0.1:1"
    run_startup()
    assert record["process_request"] is None


def test_personal_mode_installs_oauth_and_refuses_the_sandbox(startup):
    monkeypatch, record = startup
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "personal")
    set_oauth_env(monkeypatch)
    monkeypatch.setenv("CANVAS_WS_ORIGINS", "https://app.example.test")
    run_startup()
    assert isinstance(ws_server.canvas_oauth, CanvasOAuth)
    assert record["process_request"] == ws_server.canvas_oauth.process_request
    assert "sandbox_start" not in record, "personal mode never touches the sandbox"

    # The return URL must be one of the allowed WebSocket origins
    monkeypatch.setenv("CANVAS_WS_ORIGINS", "https://other.example.test")
    with pytest.raises(ValueError):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))

    monkeypatch.setenv("CANVAS_WS_ORIGINS", "https://app.example.test")
    monkeypatch.setenv("CANVAS_SANDBOX", "yes")
    with pytest.raises(RuntimeError, match="requires CANVAS_SANDBOX=no"):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))


@pytest.mark.parametrize("mode", ["", "Personal-ish", "student", "none"])
def test_unknown_account_modes_refuse_to_start(startup, mode):
    monkeypatch, record = startup
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", mode)
    with pytest.raises(RuntimeError, match="must be demo, personal, or shared"):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))
    assert "origins" not in record


# --- sandbox start in demo mode ---------------------------------------------------------------------------------

@pytest.mark.parametrize("refresh, complete", [("no", False), ("yes", True), ("yes", False)])
def test_sandbox_start_without_capture_never_contacts_canvas(monkeypatch, tmp_path, refresh, complete):
    import src.canvas_sandbox.store as store_module
    import src.canvas_sandbox.sync as sync_module

    synced = []

    async def sync(*args, **kwargs):
        synced.append(args)

    monkeypatch.setattr(sync_module, "sync", sync)
    monkeypatch.setattr(store_module.SandboxStore, "is_complete", lambda self: complete)
    monkeypatch.setattr(canvas_sandbox, "_server", None)
    monkeypatch.setenv("CANVAS_SANDBOX", "yes")
    monkeypatch.setenv("CANVAS_SANDBOX_DIR", str(tmp_path))
    monkeypatch.setenv("CANVAS_SANDBOX_REFRESH", refresh)
    monkeypatch.setenv("CANVAS_URL", "https://real.canvas.example")
    monkeypatch.setenv("CANVAS_ACCESS_TOKEN", "real-token")
    with pytest.raises(RuntimeError, match="Demo mode requires a complete Canvas sandbox"):
        asyncio.run(canvas_sandbox.start(log=lambda _: None, allow_capture=False))
    assert synced == [] and canvas_sandbox._server is None
    assert os.environ["CANVAS_ACCESS_TOKEN"] == "real-token"


# --- unbound Canvas tools ---------------------------------------------------------------------------------------

def test_unbound_tools_read_the_environment_on_every_request(monkeypatch):
    monkeypatch.delenv("CANVAS_ACCESS_TOKEN", raising=False)
    tool = CanvasListCourses()  # constructing no longer needs credentials (personal mode has none in the env)
    with pytest.raises(RuntimeError, match="CANVAS_ACCESS_TOKEN"):
        tool.account
    monkeypatch.setenv("CANVAS_URL", "https://one.example")
    monkeypatch.setenv("CANVAS_ACCESS_TOKEN", "first")
    assert tool.headers["Authorization"] == "Bearer first" and tool.base_url == "https://one.example/api/v1"
    monkeypatch.setenv("CANVAS_URL", "http://127.0.0.1:5")  # e.g. the sandbox took over
    monkeypatch.setenv("CANVAS_ACCESS_TOKEN", "sandbox-second")
    assert tool.headers["Authorization"] == "Bearer sandbox-second" and tool.canvas_url == "http://127.0.0.1:5"

    bound = CanvasListCourses(CanvasAccount(key="k", url="https://bound.example", token="bound"))
    assert bound.headers["Authorization"] == "Bearer bound", "a bound tool ignores the environment"


# --- pagination ---------------------------------------------------------------------------------------------------

def paginate(links, *, status=200):
    """A server whose /p?page=N answers with links[N] as its Link header (None: last page)."""
    requests = []

    async def page(request):
        n = int(request.query.get("page", 0))
        requests.append((request.path_qs, request.headers.get("Authorization")))
        if n == 0 and status != 200:
            return web.json_response({"errors": [{"message": "nope"}]}, status=status,
                                     headers={"Location": "/p?page=1"})
        link = links[n]
        headers = {"Link": link.format(port=request.url.port)} if link else {}
        return web.json_response([n], headers=headers)

    return requests, ("GET", "/p", page)


async def fetch(route, **kwargs):
    async with http_app(route) as url:
        async with aiohttp.ClientSession() as session:
            return await fetch_all_pages(session, f"{url}/p", {"Authorization": "Bearer t"}, **kwargs)


def test_relative_and_absolute_same_origin_links_are_followed():
    requests, route = paginate(['<?page=1>; rel="next"',
                                '<http://127.0.0.1:{port}/p?page=2>; rel="next", <?page=0>; rel="first"',
                                '<?page=0>; rel="first"'])
    assert asyncio.run(fetch(route, params={"per_page": 2})) == [0, 1, 2]
    assert requests == [("/p?per_page=2", "Bearer t"), ("/p?page=1", "Bearer t"), ("/p?page=2", "Bearer t")], \
        "the first request's params are not repeated on later pages"


@pytest.mark.parametrize("link", [
    '<http://evil.example.invalid/p?page=1>; rel="next"',      # another host
    '<http://127.0.0.1:1/p?page=1>; rel="next"',                # another port
    '<https://127.0.0.1:{port}/p?page=1>; rel="next"',          # another scheme
    '<http://user:pw@127.0.0.1:{port}/p?page=1>; rel="next"',   # credentials smuggled into the link
    '<//evil.example.invalid/p>; rel="next"',                   # scheme-relative link
])
def test_pagination_never_leaves_the_origin(link):
    requests, route = paginate([link])
    with pytest.raises(RuntimeError, match="pagination left the configured origin"):
        asyncio.run(fetch(route, raise_on_error=True))
    assert len(requests) == 1
    # Without raise_on_error the error is reported and the pages so far are kept, still without following
    requests.clear()
    assert asyncio.run(fetch(route)) == [0]
    assert len(requests) == 1


def test_redirects_are_not_followed():
    requests, route = paginate([None, None], status=302)
    with pytest.raises(RuntimeError, match=r"HTTP 302"):
        asyncio.run(fetch(route, raise_on_error=True))
    assert requests == [("/p", "Bearer t")], "the token was not sent to the redirect target"
    requests.clear()
    assert asyncio.run(fetch(route)) == []
    assert requests == [("/p", "Bearer t")]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
