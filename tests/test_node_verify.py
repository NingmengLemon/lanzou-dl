"""The download node's verification page: parsing it and answering it."""

from __future__ import annotations

from pathlib import Path
from typing import Any, cast

import httpx
import pytest

from lanzou_dl import downloader
from lanzou_dl.client import Client
from lanzou_dl.downloader import (
    DownloadError,
    NodeVerification,
    _fetch,
    _pass_node_verification,
    parse_node_verification,
)

FIXTURE = Path(__file__).parent / "fixtures" / "node_verify.html"
PAGE_URL = "https://developer4.lanrar.com/file/?TOKEN"
AJAX_URL = "https://developer4.lanrar.com/file/ajax.php"
CDN_URL = "https://zip3.webgetstore.com/abc/file.zip?fn=x.zip"
REFERER = "https://example.invalid/"


def _page() -> str:
    return FIXTURE.read_text(encoding="utf-8")


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, body: bytes) -> None:
        self._body = body
        self.closed = False

    async def __aiter__(self):
        yield self._body

    async def aclose(self) -> None:
        self.closed = True


def _streaming(
    url: str,
    body: bytes,
    content_type: str,
    *,
    status: int = 200,
    extra: dict[str, str] | None = None,
) -> httpx.Response:
    headers = {"content-type": content_type, "content-length": str(len(body))}
    if extra:
        headers.update(extra)
    request = httpx.Request("GET", url)
    return httpx.Response(status, headers=headers, stream=_Chunks(body), request=request)


def _reply(body: Any, content_type: str = "application/json") -> httpx.Response:
    request = httpx.Request("POST", AJAX_URL)
    if isinstance(body, bytes):
        return httpx.Response(
            200, headers={"content-type": content_type}, content=body, request=request
        )
    return httpx.Response(200, json=body, request=request)


class _NodeClient:
    """Minimal Client stand-in: queued GET responses, one POST reply, a shared log."""

    def __init__(
        self,
        responses: list[httpx.Response],
        reply: httpx.Response | None = None,
        log: list[tuple[Any, ...]] | None = None,
    ) -> None:
        self._responses = list(responses)
        self._reply = reply
        self.log = log if log is not None else []

    async def open_stream(
        self, method: str, url: str, headers: dict[str, str] | None = None
    ) -> httpx.Response:
        self.log.append((method, url, dict(headers or {})))
        return self._responses.pop(0)

    async def request(
        self,
        method: str,
        url: str,
        data: dict[str, str] | None = None,
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        self.log.append((method, url, dict(headers or {}), data))
        assert self._reply is not None
        return self._reply


@pytest.fixture
def log(monkeypatch: pytest.MonkeyPatch) -> list[tuple[Any, ...]]:
    """Record the verification wait alongside the client events, without waiting."""
    recorded: list[tuple[Any, ...]] = []

    async def fake_sleep(seconds: float) -> None:
        recorded.append(("sleep", seconds))

    monkeypatch.setattr(downloader.asyncio, "sleep", fake_sleep)
    return recorded


def test_parses_the_captured_verification_page() -> None:
    verification = parse_node_verification(PAGE_URL, _page())
    assert verification == NodeVerification(
        endpoint=AJAX_URL,
        file="REDACTED_FILE",
        sign="REDACTED_SIGN",
        el="2",
    )
    assert verification is not None
    # The visible #sub button is el=2; its white-on-white decoys are 1 and 3.
    assert _page().count("down_r(2);") == 1


def test_endpoint_is_read_from_the_verification_call() -> None:
    earlier = "<script>$.ajax({url:'https://example.invalid/earlier'})</script>"
    verification = parse_node_verification(PAGE_URL, earlier + _page())
    assert verification is not None
    assert verification.endpoint == AJAX_URL


def test_visible_button_number_falls_back_to_2() -> None:
    html = _page().replace('id="sub"', 'id="renamed"')
    verification = parse_node_verification(PAGE_URL, html)
    assert verification is not None
    assert verification.el == "2"


@pytest.mark.parametrize(
    "html",
    [
        "<html><body>文件不存在</body></html>",
        "<script>$.ajax({url:'ajax.php'})</script><div onclick='down_r(2);'>其他</div>",
        "<div onclick='down_r(2);'>验证并下载</div>",
    ],
)
def test_other_html_is_not_a_verification_page(html: str) -> None:
    assert parse_node_verification(PAGE_URL, html) is None


def test_verification_page_without_file_or_sign_is_an_error() -> None:
    html = (
        "<script>function down_r(el){ $.ajax({url:'ajax.php',"
        " data:{'el':el,'sign':'abc'}}); }</script>"
        "<div onclick='down_r(2);'>验证并下载</div>"
    )
    with pytest.raises(DownloadError, match="no file/sign"):
        parse_node_verification(PAGE_URL, html)


async def test_answering_waits_before_posting_and_returns_the_new_url(
    log: list[tuple[Any, ...]],
) -> None:
    client = _NodeClient([], reply=_reply({"zt": 1, "url": CDN_URL}), log=log)
    verification = parse_node_verification(PAGE_URL, _page())
    assert verification is not None

    target = await _pass_node_verification(cast(Client, client), PAGE_URL, verification)

    assert target == CDN_URL
    assert downloader.VERIFY_WAIT_SECONDS >= 2.0
    assert log == [
        ("sleep", downloader.VERIFY_WAIT_SECONDS),
        (
            "POST",
            AJAX_URL,
            {"Referer": PAGE_URL, "X-Requested-With": "XMLHttpRequest"},
            {"file": "REDACTED_FILE", "el": "2", "sign": "REDACTED_SIGN"},
        ),
    ]


@pytest.mark.parametrize(
    ("body", "match"),
    [
        ({"zt": 0, "url": "验证码错误"}, "refused"),
        ({"zt": 1, "url": "?SignError"}, "expired"),
        ({"zt": 1, "url": ""}, "no URL"),
        ({"zt": 1, "url": None}, "no URL"),
    ],
)
async def test_refused_answers_are_errors(
    log: list[tuple[Any, ...]], body: dict[str, Any], match: str
) -> None:
    client = _NodeClient([], reply=_reply(body), log=log)
    verification = NodeVerification(AJAX_URL, "f", "s", "2")
    with pytest.raises(DownloadError, match=match):
        await _pass_node_verification(cast(Client, client), PAGE_URL, verification)


async def test_non_json_reply_is_a_clear_error(log: list[tuple[Any, ...]]) -> None:
    reply = _reply(b"<html>bad gateway</html>", content_type="text/html")
    client = _NodeClient([], reply=reply, log=log)
    verification = NodeVerification(AJAX_URL, "f", "s", "2")
    with pytest.raises(DownloadError, match="instead of JSON"):
        await _pass_node_verification(cast(Client, client), PAGE_URL, verification)


async def test_fetch_answers_the_verification_page_and_downloads(
    log: list[tuple[Any, ...]], tmp_path: Path
) -> None:
    page = _streaming(PAGE_URL, _page().encode("utf-8"), "text/html; charset=utf-8")
    file_response = _streaming(CDN_URL, b"PK\x03\x04", "application/zip")
    client = _NodeClient([page, file_response], reply=_reply({"zt": 1, "url": CDN_URL}), log=log)
    part = tmp_path / "file.part"

    written = await _fetch(cast(Client, client), PAGE_URL, part, referer=REFERER)

    assert written == 4
    assert part.read_bytes() == b"PK\x03\x04"
    assert [event[0] for event in log] == ["GET", "sleep", "POST", "GET"]
    assert log[0][:2] == ("GET", PAGE_URL)
    assert log[1] == ("sleep", downloader.VERIFY_WAIT_SECONDS)
    assert log[2][:2] == ("POST", AJAX_URL)
    assert log[3][:2] == ("GET", CDN_URL)
    assert page.stream.closed and file_response.stream.closed


async def test_resume_range_is_kept_across_verification(
    log: list[tuple[Any, ...]], tmp_path: Path
) -> None:
    page = _streaming(PAGE_URL, _page().encode("utf-8"), "text/html; charset=utf-8", status=206)
    tail = _streaming(
        CDN_URL,
        b"\x03\x04",
        "application/zip",
        status=206,
        extra={"content-range": "bytes 2-3/4"},
    )
    client = _NodeClient([page, tail], reply=_reply({"zt": 1, "url": CDN_URL}), log=log)
    part = tmp_path / "file.part"
    part.write_bytes(b"PK")

    written = await _fetch(cast(Client, client), PAGE_URL, part, referer=REFERER)

    assert written == 4
    assert part.read_bytes() == b"PK\x03\x04"
    get_calls = [event for event in log if event[0] == "GET"]
    assert [event[1] for event in get_calls] == [PAGE_URL, CDN_URL]
    assert all(event[2].get("Range") == "bytes=2-" for event in get_calls)
    assert [event[0] for event in log] == ["GET", "sleep", "POST", "GET"]


async def test_206_html_error_page_is_not_appended(tmp_path: Path) -> None:
    page = _streaming(PAGE_URL, "<html>文件不存在</html>".encode(), "text/html", status=206)
    client = _NodeClient([page])
    part = tmp_path / "file.part"
    part.write_bytes(b"PK")

    with pytest.raises(DownloadError, match="文件不存在"):
        await _fetch(cast(Client, client), PAGE_URL, part, referer=REFERER)

    assert part.read_bytes() == b"PK"


async def test_non_verification_html_is_still_rejected(tmp_path: Path) -> None:
    error_page = _streaming(PAGE_URL, "<html>文件不存在</html>".encode(), "text/html")
    client = _NodeClient([error_page])
    with pytest.raises(DownloadError, match="文件不存在"):
        await _fetch(cast(Client, client), PAGE_URL, tmp_path / "x.part", referer=REFERER)


async def test_repeated_verification_pages_are_capped(
    log: list[tuple[Any, ...]], tmp_path: Path
) -> None:
    pages = [
        _streaming(PAGE_URL, _page().encode("utf-8"), "text/html; charset=utf-8")
        for _ in range(downloader.MAX_VERIFY_ROUNDS + 1)
    ]
    client = _NodeClient(pages, reply=_reply({"zt": 1, "url": PAGE_URL}), log=log)

    with pytest.raises(DownloadError, match="verification pages"):
        await _fetch(cast(Client, client), PAGE_URL, tmp_path / "x.part", referer=REFERER)

    assert sum(1 for event in log if event[0] == "sleep") == downloader.MAX_VERIFY_ROUNDS
