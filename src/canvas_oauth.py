"""Canvas OAuth for private deployments, with single-use WebSocket admission tickets."""

from __future__ import annotations

import asyncio
import hmac
import os
import secrets
import time
from http import HTTPStatus

import aiohttp
from yarl import URL

from src.canvas_account import CanvasAccount, CanvasSignInError, authenticate_canvas_account, personal_canvas_origin

COOKIE_NAME = "__Host-canvas-oauth"
TICKET_TTL = 300
MAX_PENDING_TICKETS = 256


def https_url(name: str) -> URL:
    url = URL(os.environ.get(name, ""))
    if url.scheme != "https" or not url.host or url.user is not None or url.query or url.fragment:
        raise ValueError(f"{name} must be an HTTPS URL without a query or fragment.")
    return url


def _cookie_value(header: str, name: str) -> str | None:
    """One cookie from a Cookie header. Unlike SimpleCookie, a malformed cookie from another app on the parent
    domain (a JSON value, a space, a bare name) doesn't hide ours."""
    for part in header.split(";"):
        key, sep, value = part.strip().partition("=")
        if sep and key == name:
            return value
    return None


class CanvasOAuth:
    def __init__(self, allowed_origins: list[str]):
        self.canvas = personal_canvas_origin()
        self.client_id = os.environ.get("CANVAS_OAUTH_CLIENT_ID", "").strip()
        self.client_secret = os.environ.get("CANVAS_OAUTH_CLIENT_SECRET", "")
        self.scope = os.environ.get("CANVAS_OAUTH_SCOPE", "").strip()
        self.callback = https_url("CANVAS_OAUTH_CALLBACK_URL")
        self.return_url = https_url("CANVAS_OAUTH_RETURN_URL")
        if not self.client_id or not self.client_secret:
            raise ValueError("Personal mode needs CANVAS_OAUTH_CLIENT_ID and CANVAS_OAUTH_CLIENT_SECRET.")
        if self.callback.path != "/oauth/callback" or str(self.return_url.origin()) not in allowed_origins:
            raise ValueError("Use /oauth/callback for the callback and an allowed WebSocket origin for the return URL.")
        self._tickets: dict[str, tuple[float, CanvasAccount]] = {}

    @staticmethod
    def _redirect(url: URL, cookie: str) -> tuple:
        return HTTPStatus.SEE_OTHER, [
            ("Location", str(url)), ("Set-Cookie", cookie),
            ("Cache-Control", "no-store"), ("Referrer-Policy", "no-referrer"),
        ], b""

    @staticmethod
    def _cookie(value: str, max_age: int) -> str:
        return f"{COOKIE_NAME}={value}; Max-Age={max_age}; Path=/; Secure; HttpOnly; SameSite=Lax"

    def _expire(self) -> None:
        now = time.monotonic()
        for ticket, (expires, _) in list(self._tickets.items()):
            if expires <= now:
                self._tickets.pop(ticket)

    def take_ticket(self, ticket: object) -> CanvasAccount:
        self._expire()
        entry = self._tickets.pop(ticket, None) if isinstance(ticket, str) else None
        if entry is None:
            raise CanvasSignInError("Your Canvas sign-in expired. Sign in again.")
        return entry[1]

    async def process_request(self, target: str, headers) -> tuple | None:
        path = URL(target)
        if path.path == "/oauth/start":
            state = secrets.token_urlsafe(32)
            params = {"client_id": self.client_id, "response_type": "code",
                      "redirect_uri": str(self.callback), "state": state}
            if self.scope:
                params["scope"] = self.scope
            authorize = (self.canvas / "login/oauth2/auth").with_query(params)
            return self._redirect(authorize, self._cookie(state, TICKET_TTL))
        if path.path != "/oauth/callback":
            return None

        target_url = self.return_url.with_fragment("canvas_sign_in=failed")
        if self._valid_callback(path, headers):
            try:
                account = await self._exchange(path.query["code"])
                self._expire()
                if len(self._tickets) < MAX_PENDING_TICKETS:
                    ticket = secrets.token_urlsafe(32)
                    self._tickets[ticket] = (time.monotonic() + TICKET_TTL, account)
                    asyncio.get_running_loop().call_later(TICKET_TTL, self._tickets.pop, ticket, None)
                    target_url = self.return_url.with_fragment(f"canvas_ticket={ticket}")
            except CanvasSignInError:
                pass
        return self._redirect(target_url, self._cookie("", 0))

    @staticmethod
    def _valid_callback(path: URL, headers) -> bool:
        state = path.query.get("state", "")
        if not path.query.get("code") or len(state) != 43 or not state.isascii():
            return False
        cookie = _cookie_value(headers.get("Cookie") or "", COOKIE_NAME)
        return bool(cookie and cookie.isascii() and hmac.compare_digest(cookie, state))

    async def _exchange(self, code: str) -> CanvasAccount:
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                async with session.post(
                    self.canvas / "login/oauth2/token", allow_redirects=False,
                    data={"grant_type": "authorization_code", "client_id": self.client_id,
                          "client_secret": self.client_secret, "redirect_uri": str(self.callback), "code": code},
                ) as response:
                    if response.status != 200:
                        raise ValueError("Canvas rejected the authorization code")
                    token = await response.json()
            return await authenticate_canvas_account(token.get("access_token") if isinstance(token, dict) else None)
        except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
            raise CanvasSignInError("Canvas sign-in is temporarily unavailable.") from exc
