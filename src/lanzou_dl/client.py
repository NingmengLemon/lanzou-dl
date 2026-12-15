"""HTTP layer: an async client that answers the Aliyun challenge by itself."""

from __future__ import annotations

import asyncio
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from . import acw

DEFAULT_TIMEOUT = httpx.Timeout(connect=15.0, read=300.0, write=30.0, pool=30.0)

#: How many times a single request may be replayed after solving a challenge.
MAX_CHALLENGE_ROUNDS = 3

#: ``ajaxfile.php`` answers HTTP 409 once a handful of calls land together, so
#: signing is spaced out independently of how many downloads run in parallel.
DEFAULT_RESOLVE_INTERVAL = 0.35

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


class LanzouError(RuntimeError):
    """Base class for expected, user-facing failures."""


class ChallengeFailed(LanzouError):
    """The Aliyun challenge was served again after we answered it."""


class Throttle:
    """Space out calls to an endpoint that rejects bursts.

    Slots are reserved under a lock and waited for outside it, so concurrent
    callers queue up in the order they arrived without blocking each other's
    network work.
    """

    def __init__(self, interval: float) -> None:
        self.interval = max(0.0, interval)
        self._lock = asyncio.Lock()
        self._next_slot = 0.0

    async def __aenter__(self) -> Throttle:
        async with self._lock:
            now = time.monotonic()
            wait = max(0.0, self._next_slot - now)
            self._next_slot = max(now, self._next_slot) + self.interval
        if wait:
            await asyncio.sleep(wait)
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


class Client:
    """Thin async wrapper that keeps the challenge cookies per host."""

    def __init__(
        self,
        *,
        proxy: str | None = None,
        timeout: httpx.Timeout | None = None,
        headers: dict[str, str] | None = None,
        resolve_interval: float = DEFAULT_RESOLVE_INTERVAL,
    ) -> None:
        self._http = httpx.AsyncClient(
            timeout=timeout or DEFAULT_TIMEOUT,
            follow_redirects=False,
            headers={**DEFAULT_HEADERS, **(headers or {})},
            proxy=proxy,
            trust_env=True,
        )
        self._solve_lock = asyncio.Lock()
        self.resolve_gate = Throttle(resolve_interval)

    async def __aenter__(self) -> Client:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    async def open_stream(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Send a request and return a streaming response with the challenge solved.

        Challenge responses are always small ``text/html`` documents, so they are
        buffered and inspected.  A non-HTML response is returned untouched and
        streams normally.  The caller owns the returned response and must close it.
        """
        for attempt in range(MAX_CHALLENGE_ROUNDS + 1):
            request = self._http.build_request(method, _absolute(url), **kwargs)
            response = await self._http.send(request, stream=True)

            if _media_type(response) != "text/html":
                return response

            body = await response.aread()
            await response.aclose()
            text = body.decode("utf-8", "replace")
            value = _challenge_value(text)
            if value is None:
                # A genuine HTML payload can look like this only if it is not a
                # challenge page, which is decided above by _challenge_value.
                # ``body`` is already decompressed, so the encoding headers must
                # not survive into the rebuilt response or httpx decodes it twice.
                return httpx.Response(
                    response.status_code,
                    headers=_decoded_headers(response.headers),
                    content=body,
                    request=request,
                )
            if attempt == MAX_CHALLENGE_ROUNDS:
                raise ChallengeFailed(
                    f"Aliyun challenge still served after {attempt} solved attempts: {url}"
                )
            await self._remember_cookie(value, request.url.host)

        raise AssertionError("unreachable")

    async def request(self, method: str, url: str, **kwargs: Any) -> httpx.Response:
        """Like :meth:`open_stream` but reads the whole body before returning."""
        response = await self.open_stream(method, url, **kwargs)
        try:
            await response.aread()
            return response
        finally:
            await response.aclose()

    async def _remember_cookie(self, value: str, host: str) -> None:
        async with self._solve_lock:
            self._http.cookies.set(acw.COOKIE_NAME, value, domain=host, path="/")


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def _absolute(url: str) -> str:
    """Reject a URL httpx cannot build a request from, with a readable error.

    httpx raises a bare ``ValueError: unknown url type`` straight out of urllib
    for a relative path, which surfaces as a traceback instead of something a
    user can act on. Pages do publish relative paths, so the callers resolve
    them, and anything that still gets through is a bug worth naming.
    """
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise LanzouError(f"expected an absolute http(s) URL, got {url!r}")
    return url


#: Headers that describe the wire encoding of a body we have already decoded.
_BODY_ENCODING_HEADERS = frozenset({"content-encoding", "content-length", "transfer-encoding"})


def _decoded_headers(headers: httpx.Headers) -> list[tuple[str, str]]:
    return [
        (name, value)
        for name, value in headers.multi_items()
        if name.lower() not in _BODY_ENCODING_HEADERS
    ]


def _challenge_value(text: str) -> str | None:
    if acw.COOKIE_NAME not in text:
        return None
    arg1 = acw.find_arg1(text)
    if arg1 is None:
        return None
    try:
        return acw.solve(arg1)
    except acw.ChallengeError:
        return None
