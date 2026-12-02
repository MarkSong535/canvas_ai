"""
Two students' conversations overlapping on one server must not share anything.

Alice and Bob connect over real WebSockets, each with their own fake Canvas account (the fake Canvas answers by
bearer token). The model is scripted, but its answers list exactly which course names were in the context it was
sent, so any leaked history or tool output shows up in the answer. Run with `pytest tests` or
`python tests/test_concurrent_sessions.py`.
"""

import asyncio
import json
import os
import sys
import tempfile
from http.cookies import SimpleCookie
from types import SimpleNamespace as NS

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import aiohttp  # noqa: E402
from aiohttp import web  # noqa: E402
import pytest  # noqa: E402
import websockets  # noqa: E402
from yarl import URL  # noqa: E402

from test_end_to_end import USAGE, FakeStream, chunk  # noqa: E402 - also sets placeholder env vars
from file_index_downloader import fetch_all_pages  # noqa: E402
import ws_server  # noqa: E402
from configs.canvas_agent_config import agent_config  # noqa: E402
from src.canvas_account import CanvasAccount, DEMO_ACCOUNT_KEY, authenticate_canvas_account  # noqa: E402
from src.canvas_oauth import COOKIE_NAME, CanvasOAuth  # noqa: E402
from src.models.openaillm import OpenAIServerModel  # noqa: E402
from src.registry import AGENT  # noqa: E402
from src.tools.canvas_tools import CanvasListCourses  # noqa: E402

COURSES = {
    "alice-token": [{"id": 101, "name": "Alice Organic Chemistry", "course_code": "CHEM-A"}],
    "bob-token": [{"id": 202, "name": "Bob Medieval History", "course_code": "HIST-B"}],
}
ALICE_COURSE, BOB_COURSE = "Alice Organic Chemistry", "Bob Medieval History"


class FakeCanvas:
    """Answers every request with the data of the account whose token it carries, and records who asked."""

    def __init__(self):
        self.hits = []  # (token, path)
        self.hold = {}  # token -> (arrived, release): park that account's next course-list request
        self.hold_downloads = {}  # file name -> (arrived, release)
        self.url = None

    async def start(self):
        app = web.Application()
        app.router.add_post("/login/oauth2/token", self.exchange)
        app.router.add_get("/api/v1/users/self/profile", self.profile)
        app.router.add_get("/api/v1/courses", self.courses)
        app.router.add_get("/api/v1/courses/{course_id}/modules", self.empty)
        app.router.add_get("/api/v1/courses/{course_id}/files", self.files)
        app.router.add_get("/dl/{name}", self.download)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        self.url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"

    async def stop(self):
        await self.runner.cleanup()

    def _token(self, request):
        token = request.headers.get("Authorization", "").removeprefix("Bearer ")
        self.hits.append((token, request.path))
        if token not in COURSES:
            raise web.HTTPUnauthorized()
        return token

    async def profile(self, request):
        token = self._token(request)
        return web.json_response({"id": {"alice-token": 101, "bob-token": 202}[token]})

    async def exchange(self, request):
        data = await request.post()
        assert data["grant_type"] == "authorization_code"
        assert data["client_id"] == "oauth-test-client"
        assert data["client_secret"] == "oauth-test-secret"
        assert data["redirect_uri"] == "https://socket.example.test/oauth/callback"
        if data["code"] not in {"alice", "bob"}:
            return web.json_response({"error": "invalid_grant"}, status=400)
        return web.json_response({"access_token": f"{data['code']}-token", "expires_in": 3600})

    async def courses(self, request):
        token = self._token(request)
        if token in self.hold:
            arrived, release = self.hold.pop(token)
            arrived.set()
            await release.wait()
        return web.json_response(COURSES[token])

    async def empty(self, request):
        self._token(request)
        return web.json_response([])

    async def files(self, request):
        token = self._token(request)
        owner = token.split("-")[0]
        if int(request.match_info["course_id"]) not in {c["id"] for c in COURSES[token]}:
            raise web.HTTPForbidden()
        body = f"{owner}'s notes"
        return web.json_response([{"id": 1, "display_name": f"{owner}_notes.txt", "size": len(body),
                                   "url": f"{self.url}/dl/{owner}_notes.txt"}])

    async def download(self, request):
        name = request.match_info["name"]
        if name in self.hold_downloads:
            arrived, release = self.hold_downloads.pop(name)
            arrived.set()
            await release.wait()
        return web.Response(text=f"{name.split('_')[0]}'s notes")


class ContextEchoModel:
    """Per-conversation scripted model. Each step either calls canvas_list_courses or answers with the course
    names found anywhere in the context it was sent, so the answer exposes exactly what the agent remembered."""

    def __init__(self, steps):
        self.steps = list(steps)
        self.requests = []

    async def create(self, **kwargs):
        self.requests.append(kwargs["messages"])
        step = self.steps.pop(0)
        call_id = f"c{len(self.requests)}"
        if step == "tool":
            return FakeStream([chunk(tool=(0, call_id, "canvas_list_courses", "{}")), chunk(usage=USAGE)])
        context = json.dumps(kwargs["messages"], default=str)
        seen = [name for name in (ALICE_COURSE, BOB_COURSE) if name in context]
        answer = json.dumps({"answer": "Courses I know about: " + (", ".join(seen) or "none")})
        return FakeStream([chunk(tool=(0, call_id, "final_answer_tool", answer)), chunk(usage=USAGE)])


def agent_for(account, model_steps):
    """A real agent with the real Canvas tool bound to `account`, driven by the context-echo model."""
    completions = ContextEchoModel(model_steps[account.key])
    model = OpenAIServerModel(model_id="gpt-5.4-mini", api_key="sk-test",
                              http_client=NS(chat=NS(completions=completions)), reasoning_effort="none")
    agent = AGENT.build(dict(
        type="general_agent", config=agent_config, model=model, tools=[CanvasListCourses(account)],
        max_steps=5, stream_outputs=True, max_history_turns=agent_config["max_history_turns"],
        name="canvas_student_agent", description="test",
    ))
    agent.completions = completions
    return agent


async def recv_until_final(socket, frames):
    """Collect frames until the reply that ends a request (an answer, a status or an error)."""
    while True:
        frame = json.loads(await asyncio.wait_for(socket.recv(), timeout=10))
        frames.append(frame)
        if frame.get("type") == "answer" or "status" in frame or "error" in frame:
            return frame


def configure_oauth(monkeypatch, canvas_url):
    monkeypatch.setenv("CANVAS_URL", canvas_url)
    monkeypatch.setenv("CANVAS_OAUTH_CLIENT_ID", "oauth-test-client")
    monkeypatch.setenv("CANVAS_OAUTH_CLIENT_SECRET", "oauth-test-secret")
    monkeypatch.setenv("CANVAS_OAUTH_CALLBACK_URL", "https://socket.example.test/oauth/callback")
    monkeypatch.setenv("CANVAS_OAUTH_RETURN_URL", "https://app.example.test/canvas/")
    oauth = CanvasOAuth(["https://app.example.test"])
    monkeypatch.setattr(ws_server, "canvas_oauth", oauth)
    return oauth


async def oauth_result(server_url, code, *, matching_state=True):
    async with aiohttp.ClientSession() as session:
        async with session.get(server_url + "/oauth/start", allow_redirects=False) as resp:
            assert resp.status == 303
            authorize = URL(resp.headers["Location"])
            assert authorize.path == "/login/oauth2/auth"
            assert authorize.query["response_type"] == "code"
            cookie = SimpleCookie(resp.headers["Set-Cookie"])[COOKIE_NAME]
            assert cookie["secure"] and cookie["httponly"] and cookie["samesite"] == "Lax"
        state = authorize.query["state"] if matching_state else "A" * 43
        async with session.get(server_url + "/oauth/callback", params={"code": code, "state": state},
                               headers={"Cookie": f"{COOKIE_NAME}={cookie.value}"}, allow_redirects=False) as resp:
            assert resp.status == 303
            assert resp.headers["Cache-Control"] == "no-store"
            return URL(resp.headers["Location"])


async def _overlapping_chats(monkeypatch):
    canvas = FakeCanvas()
    await canvas.start()
    oauth = configure_oauth(monkeypatch, canvas.url)
    model_steps = {"alice-token": ["tool", "answer", "answer"], "bob-token": ["tool", "answer"]}
    agents = {}

    def factory(account):
        name = account.token.removesuffix("-token")
        agents[name] = agent_for(account, {account.key: model_steps[account.token]})
        return agents[name]

    async def accept(token):
        return token == "turnstile-test"

    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "personal")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 2)
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", factory)
    monkeypatch.setattr(ws_server, "verify_turnstile_token", accept)
    server = await ws_server.serve(ws_server.websocket_handler, "127.0.0.1", 0, process_request=oauth.process_request)
    address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    frames = {"alice": [], "bob": []}
    try:
        alice = await websockets.connect(f"ws://{address}")
        bob = await websockets.connect(f"ws://{address}")
        for name, socket in (("alice", alice), ("bob", bob)):
            result = await oauth_result(f"http://{address}", name)
            ticket = result.fragment.removeprefix("canvas_ticket=")
            assert result == URL(f"https://app.example.test/canvas/#canvas_ticket={ticket}")
            assert f"{name}-token" not in str(result)
            await socket.send(json.dumps({"type": "verify", "token": "turnstile-test", "canvas_ticket": ticket}))
            assert await recv_until_final(socket, frames[name]) == {"status": "verified"}

        # Alice's course lookup is parked inside Canvas while Bob finishes a whole turn and resets
        alice_waiting, release_alice = asyncio.Event(), asyncio.Event()
        canvas.hold["alice-token"] = (alice_waiting, release_alice)
        await alice.send(json.dumps({"type": "chat", "query": "What are my courses?"}))
        await asyncio.wait_for(alice_waiting.wait(), timeout=10)

        await bob.send(json.dumps({"type": "chat", "query": "What are my courses?"}))
        bob_answer = await recv_until_final(bob, frames["bob"])
        await bob.send(json.dumps({"type": "reset"}))
        assert await recv_until_final(bob, frames["bob"]) == {"status": "reset"}
        assert agents["bob"].memory.steps == []

        release_alice.set()
        alice_answer = await recv_until_final(alice, frames["alice"])

        # Bob leaves; Alice's conversation carries on with her own history
        await bob.close()
        await alice.send(json.dumps({"type": "chat", "query": "Remind me which ones those were?"}))
        alice_follow_up = await recv_until_final(alice, frames["alice"])
        await alice.close()
    finally:
        server.close()
        await server.wait_closed()
        await canvas.stop()
    return canvas, agents, frames, bob_answer, alice_answer, alice_follow_up


def test_overlapping_conversations_stay_separate(monkeypatch):
    monkeypatch.delenv("CANVAS_ACCESS_TOKEN", raising=False)
    canvas, agents, frames, bob_answer, alice_answer, alice_follow_up = asyncio.run(_overlapping_chats(monkeypatch))

    # Each Canvas request used the right student's credentials (one course lookup each)
    assert sorted(canvas.hits) == [
        (token, path) for token in ("alice-token", "bob-token")
        for path in ("/api/v1/courses", "/api/v1/users/self/profile")
    ]

    # Each socket got only its own progress frames and answer
    assert bob_answer["answer"] == f"Courses I know about: {BOB_COURSE}"
    assert alice_answer["answer"] == f"Courses I know about: {ALICE_COURSE}"
    for name, other in (("alice", BOB_COURSE), ("bob", ALICE_COURSE)):
        assert other not in json.dumps(frames[name]), f"{name} received the other student's data"
    assert [f for f in frames["bob"] if f.get("type") == "tool"] == [{"type": "tool", "name": "canvas_list_courses"}]
    assert [f for f in frames["alice"] if f.get("type") == "tool"] == [{"type": "tool", "name": "canvas_list_courses"}]

    # Alice's follow-up, after Bob's reset and disconnect, answered from her own history without a new lookup
    assert alice_follow_up["answer"] == f"Courses I know about: {ALICE_COURSE}"
    follow_up_context = json.dumps(agents["alice"].completions.requests[-1], default=str)
    assert ALICE_COURSE in follow_up_context and BOB_COURSE not in follow_up_context
    assert agents["alice"].completions.steps == [] and agents["bob"].completions.steps == []


async def _overlapping_downloads(workdir):
    canvas = FakeCanvas()
    await canvas.start()
    conversations = {
        name: ws_server.Conversation(account=CanvasAccount(key=name, url=canvas.url, token=f"{name}-token"),
                                     agent=None)
        for name in ("alice", "bob")
    }

    async def ignore(frame):
        raise AssertionError(f"downloads stream nothing: {frame}")

    async def download(name):
        conversation = conversations[name]
        listing = await ws_server.handle_message(conversation, {"type": "download"}, ignore)
        result = await ws_server.handle_message(conversation, {"type": "download", "course_indices": [1]}, ignore)
        return listing, result

    try:
        # Alice's file transfer is parked until Bob's whole job has finished, so the two jobs overlap
        alice_waiting, release_alice = asyncio.Event(), asyncio.Event()
        canvas.hold_downloads["alice_notes.txt"] = (alice_waiting, release_alice)
        alice_job = asyncio.ensure_future(download("alice"))
        await asyncio.wait_for(alice_waiting.wait(), timeout=10)
        bob_listing, bob_result = await download("bob")
        assert not alice_job.done()
        release_alice.set()
        alice_listing, alice_result = await asyncio.wait_for(alice_job, timeout=10)
    finally:
        await canvas.stop()
    return canvas, conversations, (alice_listing, alice_result), (bob_listing, bob_result)


def test_overlapping_downloads_stay_separate():
    previous = os.getcwd()
    saved_key = os.environ.pop("OPENAI_API_KEY", None)  # no knowledge-base upload: nothing leaves the machine
    with tempfile.TemporaryDirectory() as workdir:
        os.chdir(workdir)
        try:
            canvas, conversations, alice, bob = asyncio.run(_overlapping_downloads(workdir))
            files = sorted(
                os.path.relpath(os.path.join(dirpath, f), workdir)
                for dirpath, _, names in os.walk(workdir) for f in names if f.endswith(".txt")
            )
            contents = {path: open(os.path.join(workdir, path)).read() for path in files}
        finally:
            os.chdir(previous)
            if saved_key is not None:
                os.environ["OPENAI_API_KEY"] = saved_key

    for (listing, result), course in ((alice, COURSES["alice-token"][0]), (bob, COURSES["bob-token"][0])):
        # Selections: each saw and picked only its own course list
        assert [c["id"] for c in listing["courses"]] == [course["id"]]
        assert result["status"] == "completed"
        # Counters: one course and one file each, no matter how the jobs interleaved
        stats = result["stats"]
        assert (stats["courses"], stats["files_total"], stats["files_downloaded"], stats["errors"]) == (1, 1, 1, [])
    assert all(c.pending_courses is None for c in conversations.values())

    # Output: each student's files are in their own folder, with their own content
    assert files == [
        os.path.join("file_index_students", "alice", "CHEM-A_Alice Organic Chemistry", "Files", "alice_notes.txt"),
        os.path.join("file_index_students", "bob", "HIST-B_Bob Medieval History", "Files", "bob_notes.txt"),
    ]
    assert [contents[f] for f in files] == ["alice's notes", "bob's notes"]

    # Every Canvas call used the token of the account whose course it touched
    for token, path in canvas.hits:
        if path.startswith("/api/v1/courses/"):
            course_id = int(path.split("/")[4])
            assert course_id in {c["id"] for c in COURSES[token]}, (token, path)


def test_request_limit_queues_instead_of_refusing():
    assert ws_server._parse_max_concurrent_requests(None) is None
    assert ws_server._parse_max_concurrent_requests("  ") is None
    assert ws_server._parse_max_concurrent_requests("abc") is None
    assert ws_server._parse_max_concurrent_requests("0") == 1
    assert ws_server._parse_max_concurrent_requests("3") == 3

    started, release_first = [], asyncio.Event()

    async def request(name):
        started.append(name)
        if name == "first":
            await release_first.wait()
        return {"done": name}

    async def run():
        first = asyncio.ensure_future(ws_server._run_request(lambda: request("first")))
        second = asyncio.ensure_future(ws_server._run_request(lambda: request("second")))
        await asyncio.sleep(0.05)
        waiting = list(started)  # the second must still be queued behind the first
        release_first.set()
        return waiting, await first, await second

    saved = ws_server.MAX_CONCURRENT_REQUESTS
    ws_server.MAX_CONCURRENT_REQUESTS = 1
    try:
        waiting, first, second = asyncio.run(run())
    finally:
        ws_server.MAX_CONCURRENT_REQUESTS = saved
    assert waiting == ["first"]
    assert (first, second) == ({"done": "first"}, {"done": "second"})


def test_demo_only_admits_one_sandbox_session_and_expires_an_idle_slot(monkeypatch):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "demo")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 20)
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 1 / 120)
    monkeypatch.setenv("CANVAS_URL", "http://127.0.0.1:1234")
    monkeypatch.setenv("CANVAS_ACCESS_TOKEN", "sandbox-test")
    monkeypatch.setattr(ws_server.canvas_sandbox, "active_url", lambda: "http://127.0.0.1:1234")
    accounts = []

    async def verify(token):
        return token == "turnstile-test"

    async def join(socket):
        await socket.send(json.dumps({"type": "verify", "token": "turnstile-test", "canvas_ticket": "ignored"}))
        return await recv_until_final(socket, [])

    async def run():
        async with websockets.serve(ws_server.websocket_handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with websockets.connect(url) as first, websockets.connect(url) as second:
                assert await join(first) == {"status": "verified"}
                assert await join(second) == {"status": "queued", "position": 1, "eta_seconds": 1}
                assert len(accounts) == 1
                assert (await recv_until_final(first, []))["status"] == "session_expired"
                assert await recv_until_final(second, []) == {"status": "verified"}

    monkeypatch.setattr(ws_server, "verify_turnstile_token", verify)
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", accounts.append)
    asyncio.run(run())
    assert [(account.key, account.token) for account in accounts] == [(DEMO_ACCOUNT_KEY, "sandbox-test")] * 2
    assert all(not account.owns_vector_store(NS(metadata={})) for account in accounts)
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_waiting_chats_advance_in_order_when_tabs_close(monkeypatch):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 1)
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 10)
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", lambda _: object())

    async def verify(token):
        return token == "turnstile-test"

    monkeypatch.setattr(ws_server, "verify_turnstile_token", verify)

    async def join(socket):
        await socket.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
        return await recv_until_final(socket, [])

    async def run():
        work_cancelled = asyncio.Event()

        async def work(conversation, message, send):
            await send({"type": "delta", "text": "started"})
            try:
                await asyncio.Future()
            finally:
                work_cancelled.set()

        monkeypatch.setattr(ws_server, "handle_message", work)
        async with websockets.serve(ws_server.websocket_handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with (websockets.connect(url) as active, websockets.connect(url) as leaving,
                        websockets.connect(url) as next_chat, websockets.connect(url) as following):
                assert await join(active) == {"status": "verified"}
                assert await join(leaving) == {"status": "queued", "position": 1, "eta_seconds": 600}
                assert await join(next_chat) == {"status": "queued", "position": 2, "eta_seconds": 1200}
                assert await join(following) == {"status": "queued", "position": 3, "eta_seconds": 1800}
                await leaving.close()
                assert await recv_until_final(next_chat, []) == {"status": "queued", "position": 1, "eta_seconds": 600}
                assert (await recv_until_final(following, []))["position"] == 2

                # Closing an active tab cancels its work and admits the oldest waiter on its existing socket.
                await active.send(json.dumps({"type": "chat", "query": "test"}))
                assert json.loads(await asyncio.wait_for(active.recv(), 5)) == {"type": "delta", "text": "started"}
                await active.close()
                assert await recv_until_final(next_chat, []) == {"status": "verified"}
                assert work_cancelled.is_set()
                assert (await recv_until_final(following, []))["position"] == 1
                await next_chat.close()
                assert await recv_until_final(following, []) == {"status": "verified"}

    asyncio.run(run())
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_queue_eta_divides_the_combined_remaining_work_by_capacity(monkeypatch):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 2)
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 10)
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", lambda _: object())

    async def verify(token):
        return token == "turnstile-test"

    monkeypatch.setattr(ws_server, "verify_turnstile_token", verify)

    async def run():
        async with websockets.serve(ws_server.websocket_handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with (websockets.connect(url) as first, websockets.connect(url) as second,
                        websockets.connect(url) as third, websockets.connect(url) as fourth):
                for socket in (first, second):
                    await socket.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
                    assert await recv_until_final(socket, []) == {"status": "verified"}
                deadline_one, deadline_two = ws_server._active_chats.keys()
                now = asyncio.get_running_loop().time()
                ws_server._active_chats.update({deadline_one: now + 240, deadline_two: now + 360})
                await third.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
                assert await recv_until_final(third, []) == {"status": "queued", "position": 1, "eta_seconds": 300}
                await fourth.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
                assert await recv_until_final(fourth, []) == {"status": "queued", "position": 2, "eta_seconds": 600}

    asyncio.run(run())
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_demo_refuses_to_start_without_a_complete_snapshot(monkeypatch, tmp_path):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "demo")
    monkeypatch.setattr(ws_server, "WSS_ENABLED", False)  # a local .env may enable TLS with absent cert files
    monkeypatch.setenv("CANVAS_SANDBOX", "yes")
    monkeypatch.setenv("CANVAS_SANDBOX_DIR", str(tmp_path))
    with pytest.raises(RuntimeError, match="requires a complete Canvas sandbox"):
        asyncio.run(ws_server.run_server(host="127.0.0.1", port=0))


def test_session_deadline_cancels_active_work(monkeypatch):
    monkeypatch.setattr(ws_server, "SESSION_DURATION_MINUTES", 1 / 120)
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "shared")
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", lambda _: object())

    async def verify(token):
        return token == "turnstile-test"

    async def run():
        cancelled = asyncio.Event()

        async def work(conversation, message, send):
            await send({"type": "delta", "text": "started"})
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

        monkeypatch.setattr(ws_server, "handle_message", work)
        async with websockets.serve(ws_server.websocket_handler, "127.0.0.1", 0) as server:
            url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
            async with websockets.connect(url) as socket:
                await socket.send(json.dumps({"type": "verify", "token": "turnstile-test"}))
                assert await recv_until_final(socket, []) == {"status": "verified"}
                await socket.send(json.dumps({"type": "chat", "query": "test"}))
                assert json.loads(await asyncio.wait_for(socket.recv(), 5)) == {"type": "delta", "text": "started"}
                assert (await recv_until_final(socket, []))["status"] == "session_expired"
                assert cancelled.is_set()

    monkeypatch.setattr(ws_server, "verify_turnstile_token", verify)
    asyncio.run(run())
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_personal_mode_rejects_forged_oauth_state_and_reused_sign_in_tickets(monkeypatch):
    monkeypatch.setattr(ws_server, "ACCOUNT_MODE", "personal")
    monkeypatch.setattr(ws_server, "MAX_CONVERSATIONS", 1)
    factory_calls = []

    async def verify(token):
        return token == "turnstile-test"

    async def run():
        canvas = FakeCanvas()
        await canvas.start()
        oauth = configure_oauth(monkeypatch, canvas.url)
        try:
            async with ws_server.serve(ws_server.websocket_handler, "127.0.0.1", 0,
                                       process_request=oauth.process_request) as server:
                address = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
                assert (await oauth_result(f"http://{address}", "alice", matching_state=False)).fragment == "canvas_sign_in=failed"
                assert canvas.hits == []
                assert (await oauth_result(f"http://{address}", "wrong")).fragment == "canvas_sign_in=failed"
                ticket = (await oauth_result(f"http://{address}", "alice")).fragment.removeprefix("canvas_ticket=")
                for token, expected in ((None, "sign_in_error"), (ticket, "verified"), (ticket, "sign_in_error")):
                    async with websockets.connect(f"ws://{address}") as socket:
                        await socket.send(json.dumps({"type": "verify", "token": "turnstile-test", "canvas_ticket": token}))
                        assert (await recv_until_final(socket, []))["status"] == expected
                        if expected == "sign_in_error":
                            await socket.wait_closed()
                            assert socket.close_code == 1008
                account = await authenticate_canvas_account("alice-token")
                assert account == factory_calls[0]
                assert account.storage_root.name.startswith("canvas-")
        finally:
            await canvas.stop()

    monkeypatch.setattr(ws_server, "verify_turnstile_token", verify)
    monkeypatch.setattr(ws_server, "AGENT_FACTORY", factory_calls.append)
    asyncio.run(run())
    assert len(factory_calls) == 1
    assert not ws_server._active_chats and not ws_server._waiting_chats


def test_canvas_pagination_keeps_credentials_on_the_configured_origin():
    async def run():
        requests = []

        async def pages(request):
            requests.append((request.path_qs, request.headers["Authorization"]))
            if "page" not in request.query:
                link = '<?page=2>; rel="next"'
            else:
                link = '<https://other.example.invalid/courses>; rel="next"'
            return web.json_response([], headers={"Link": link})

        app = web.Application()
        app.router.add_get("/courses", pages)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            site = web.TCPSite(runner, "127.0.0.1", 0)
            await site.start()
            _, port = runner.addresses[0]
            async with aiohttp.ClientSession() as session:
                with pytest.raises(RuntimeError, match="pagination left the configured origin"):
                    await fetch_all_pages(session, f"http://127.0.0.1:{port}/courses",
                                          {"Authorization": "Bearer test"}, raise_on_error=True)
        finally:
            await runner.cleanup()
        assert requests == [("/courses", "Bearer test"), ("/courses?page=2", "Bearer test")]

    asyncio.run(run())


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
