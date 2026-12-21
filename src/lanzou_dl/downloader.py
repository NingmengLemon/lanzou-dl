"""Fetching the resolved URLs onto disk, with resume and integrity checks."""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin

import httpx

from .client import Client, LanzouError
from .jsparse import FIRST_AJAX, PageFormatError, ajax_data, ajax_url
from .share import RemoteFile, ShareRef, resolve_download_url

CHUNK_SIZE = 1 << 16

#: A download link is a short-lived token, so re-resolving is cheaper than
#: guessing how long it stays valid.
MAX_REDIRECTS = 10

#: A node that keeps serving verification pages is looping, not progressing.
MAX_VERIFY_ROUNDS = 3

#: The download node's verification page refuses an answer until its two
#: second loader has passed; post after that, with a little margin.
VERIFY_WAIT_SECONDS = 2.1

#: The visible button on that page calls ``down_r(2)``; its ``el=1`` and
#: ``el=3`` siblings are white-on-white ``.goto`` decoys.
_DEFAULT_VERIFY_EL = "2"
_SUB_BUTTON_EL_RE = re.compile(r"""id=["']sub["'][^>]*>.*?down_r\(\s*(\d+)\s*\)""", re.DOTALL)

_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_DOTS_AND_SPACES = re.compile(r"[. ]+$")
_RESERVED_NAMES = {
    "con",
    "prn",
    "aux",
    "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}
_MAX_NAME_LENGTH = 200

_ERROR_MARKERS = (
    "地址超时",
    "网页超时",
    "文件不存在",
    "已被删除",
    "分享文件已被取消",
    "获取失败",
)

_CONTENT_RANGE_TOTAL = re.compile(r"/(\d+)\s*$")


class DownloadError(LanzouError):
    """A file could not be fetched intact."""


@dataclass(frozen=True)
class NodeVerification:
    """The download node's "abnormal network" page, and the answer it wants."""

    endpoint: str
    file: str
    sign: str
    el: str


def parse_node_verification(page_url: str, html: str) -> NodeVerification | None:
    """Read the download node's verification page, or return ``None``.

    The node serves this page on the ``/file/`` URL instead of a redirect when
    it distrusts the client; a non-``zh-CN`` ``Accept-Language`` is enough to
    cause it.  The page posts ``file`` and ``sign`` from its own ``$.ajax``
    call to ``ajax.php`` beside the page.  Three buttons say 验证并下载: the
    visible one calls ``down_r(2)``, while ``down_r(1)`` and ``down_r(3)`` are
    white-on-white decoys that only reload the page.  The visible button's
    number is read from its ``#sub`` element, falling back to 2 (the number
    every live page has used) if that markup changes.

    Returns ``None`` for any other HTML, leaving error-page handling as it was.
    """
    if "验证并下载" not in html or "down_r" not in html or "ajax.php" not in html:
        return None
    try:
        fields = ajax_data(html, marker="ajax.php", skip=frozenset({"el"}))
        # Anchor the endpoint on the call that carries this data object, not
        # on an unrelated ``$.ajax`` that might precede it on a future page.
        marker_at = html.find("ajax.php")
        call_at = html.rfind(FIRST_AJAX, 0, marker_at + 1)
        source = html[call_at:] if call_at >= 0 else html
        route = ajax_url(source, marker=FIRST_AJAX)
    except PageFormatError as exc:
        raise DownloadError(f"cannot read the download node's verification page: {exc}") from exc
    file = fields.get("file", "")
    sign = fields.get("sign", "")
    if not file or not sign:
        raise DownloadError("the download node's verification page has no file/sign fields")
    match = _SUB_BUTTON_EL_RE.search(html)
    el = match.group(1) if match else _DEFAULT_VERIFY_EL
    return NodeVerification(endpoint=urljoin(page_url, route), file=file, sign=sign, el=el)


async def _pass_node_verification(
    client: Client, page_url: str, verification: NodeVerification
) -> str:
    """Answer the verification page and return the fresh URL it yields."""
    await asyncio.sleep(VERIFY_WAIT_SECONDS)
    response = await client.request(
        "POST",
        verification.endpoint,
        data={"file": verification.file, "el": verification.el, "sign": verification.sign},
        headers={"Referer": page_url, "X-Requested-With": "XMLHttpRequest"},
    )
    try:
        result = response.json()
    except ValueError as exc:
        snippet = re.sub(r"\s+", " ", response.text)[:200]
        raise DownloadError(
            f"download node verification returned HTTP {response.status_code} "
            f"{response.headers.get('content-type', '?')} instead of JSON: {snippet!r}"
        ) from exc
    if not isinstance(result, dict):
        raise DownloadError(f"download node verification returned non-object JSON: {result!r}")
    target = str(result.get("url") or "")
    if str(result.get("zt")) != "1":
        raise DownloadError(f"download node verification was refused: {target or result}")
    if "SignError" in target:
        raise DownloadError("download node verification expired (SignError)")
    if not target:
        raise DownloadError("download node verification returned no URL")
    return urljoin(page_url, target)


@dataclass
class FileResult:
    """Outcome for one file, used for the progress log and the final summary."""

    name: str
    status: str  # "downloaded" | "skipped" | "failed"
    size: int = 0
    seconds: float = 0.0
    error: str | None = None
    #: SHA-256 of the file as it now sits on disk; ``None`` when not computed.
    sha256: str | None = None
    #: How many attempts this file took; above 1 means a retry was needed.
    attempts: int = 1


def sha256_file(path: Path, chunk_size: int = 1 << 20) -> str:
    """Hash a file by streaming it, so large downloads do not need to fit in RAM."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def safe_filename(name: str) -> str:
    """Make *name* usable on Windows and POSIX without losing its shape."""
    cleaned = _ILLEGAL_CHARS.sub("_", name or "").strip()
    cleaned = _DOTS_AND_SPACES.sub("", cleaned)
    if not cleaned or cleaned in {".", ".."}:
        return "unnamed"

    stem, dot, suffix = cleaned.rpartition(".")
    if not dot:
        stem, suffix = cleaned, ""
    if stem.lower() in _RESERVED_NAMES:
        stem = f"_{stem}"

    if len(stem) + len(suffix) + 1 > _MAX_NAME_LENGTH:
        stem = stem[: _MAX_NAME_LENGTH - len(suffix) - 1]
    return f"{stem}.{suffix}" if suffix else stem


def plan_paths(files: Iterable[RemoteFile], directory: Path) -> list[Path]:
    """Map every file to a distinct path, disambiguating collisions with `` (n)``."""
    planned: list[Path] = []
    taken: set[str] = set()
    for remote in files:
        base = safe_filename(remote.name)
        stem, dot, suffix = base.rpartition(".")
        # rpartition on a name without a dot yields ("", "", name); normalise it.
        if not dot:
            stem, suffix = base, ""
        candidate = base
        counter = 2
        while candidate.casefold() in taken:
            candidate = f"{stem} ({counter})" + (f".{suffix}" if suffix else "")
            counter += 1
        taken.add(candidate.casefold())
        planned.append(directory / candidate)
    return planned


async def download_all(
    client: Client,
    ref: ShareRef,
    files: list[RemoteFile],
    directory: Path,
    *,
    jobs: int = 4,
    retries: int = 4,
    overwrite: bool = False,
    password: str | None = None,
    checksum: bool = True,
    on_done: Callable[[FileResult], None] | None = None,
) -> list[FileResult]:
    """Download *files* into *directory* with a bounded number of workers."""
    directory.mkdir(parents=True, exist_ok=True)
    paths = plan_paths(files, directory)

    queue: asyncio.Queue[tuple[RemoteFile, Path]] = asyncio.Queue()
    for item in zip(files, paths, strict=True):
        queue.put_nowait(item)

    results: list[FileResult] = []
    lock = asyncio.Lock()

    async def worker() -> None:
        while True:
            try:
                remote, path = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            try:
                result = await download_one(
                    client,
                    ref,
                    remote,
                    path,
                    retries=retries,
                    overwrite=overwrite,
                    password=password,
                    checksum=checksum,
                )
            except (LanzouError, httpx.HTTPError, OSError) as exc:
                result = FileResult(name=remote.name, status="failed", error=describe_error(exc))
            async with lock:
                results.append(result)
                if on_done is not None:
                    on_done(result)

    workers = [asyncio.create_task(worker()) for _ in range(max(1, min(jobs, len(files) or 1)))]
    try:
        await asyncio.gather(*workers)
    except asyncio.CancelledError:
        for task in workers:
            task.cancel()
        raise

    order = {remote.name: index for index, remote in enumerate(files)}
    results.sort(key=lambda result: order.get(result.name, len(order)))
    return results


async def download_one(
    client: Client,
    ref: ShareRef,
    remote: RemoteFile,
    path: Path,
    *,
    retries: int = 4,
    overwrite: bool = False,
    password: str | None = None,
    checksum: bool = True,
) -> FileResult:
    """Download a single file, re-resolving its link before every attempt."""
    if path.exists():
        existing = path.stat().st_size
        if not overwrite and _looks_complete(existing, remote.size_bytes, remote.size_slack):
            return FileResult(
                name=remote.name,
                status="skipped",
                size=existing,
                sha256=sha256_file(path) if checksum else None,
            )

    part = path.with_name(path.name + ".part")
    started = time.monotonic()
    last_error: Exception | None = None
    attempt = 0

    for attempt in range(1, retries + 1):
        try:
            url = await resolve_download_url(client, ref, remote, password)
            size = await _fetch(client, url, part, referer=f"https://{ref.host}/")
            part.replace(path)
            return FileResult(
                name=remote.name,
                status="downloaded",
                size=size,
                seconds=time.monotonic() - started,
                sha256=sha256_file(path) if checksum else None,
                attempts=attempt,
            )
        except (LanzouError, httpx.HTTPError, OSError) as exc:
            last_error = exc
            if attempt < retries:
                # Lanzou throttles bursts with HTTP 409, and the window outlives
                # a short retry, so back off generously and jitter the sleep.
                await asyncio.sleep(min(2.0**attempt, 12.0) * random.uniform(0.75, 1.25))

    return FileResult(
        name=remote.name,
        status="failed",
        seconds=time.monotonic() - started,
        error=describe_error(last_error),
        attempts=attempt,
    )


def describe_error(error: BaseException | None) -> str:
    """Name the failure even when the exception carries no message.

    ``TimeoutError`` and a bare ``OSError`` stringify to "", and a report that
    says a file failed without saying how is worse than useless: the retry that
    succeeded gave no way to tell what the first attempt hit.
    """
    if error is None:  # pragma: no cover - defensive, callers always pass one
        return "unknown error"
    message = str(error).strip()
    name = type(error).__name__
    return f"{name}: {message}" if message else name


async def _fetch(client: Client, url: str, part: Path, *, referer: str) -> int:
    """Stream *url* into *part*, resuming a truncated ``.part`` when possible."""
    offset = part.stat().st_size if part.exists() else 0
    headers = {"Referer": referer, "Accept": "*/*"}
    if offset:
        headers["Range"] = f"bytes={offset}-"

    response, final_url = await _open_download(client, url, headers)

    try:
        if response.status_code == 416 and offset:
            # The leftover part is already the whole file; let the size check decide.
            raise DownloadError(f"resume range rejected (HTTP 416) for {final_url}")
        if response.status_code not in (200, 206):
            raise DownloadError(f"HTTP {response.status_code} for {final_url}")

        if offset and response.status_code == 200:
            offset = 0  # the server ignored Range and restarted from scratch

        expected = _expected_size(response, offset)

        part.parent.mkdir(parents=True, exist_ok=True)
        written = offset
        with part.open("ab" if offset else "wb") as handle:
            async for chunk in response.aiter_bytes(CHUNK_SIZE):
                handle.write(chunk)
                written += len(chunk)
    finally:
        await response.aclose()

    if expected is not None and written != expected:
        raise DownloadError(f"size mismatch for {final_url}: got {written}, expected {expected}")
    if written == 0:
        raise DownloadError(f"empty response body for {final_url}")
    return written


async def _open_download(
    client: Client, url: str, headers: dict[str, str]
) -> tuple[httpx.Response, str]:
    """Open *url* for streaming, following redirects and answering verification.

    A 200 or 206 with an HTML body is read here: the verification page is
    answered and the loop continues at the URL it yields, and any other HTML
    page is a clear error instead of being streamed into the file.  A 206 is
    read too because a resume request can meet the same page, and an HTML body
    must never be appended to a ``.part`` file.
    """
    current = url
    redirects = 0
    verifications = 0
    while True:
        response = await client.open_stream("GET", current, headers=headers)
        status = response.status_code
        if status in (301, 302, 303, 307, 308):
            location = response.headers.get("location")
            await response.aclose()
            if not location:
                raise DownloadError(f"HTTP {status} without a Location header: {current}")
            redirects += 1
            if redirects > MAX_REDIRECTS:
                raise DownloadError(f"more than {MAX_REDIRECTS} redirects starting at {url}")
            current = urljoin(current, location)
            continue
        if status in (200, 206) and _is_html(response):
            body = await response.aread()
            await response.aclose()
            text = body.decode("utf-8", "replace")
            verification = parse_node_verification(current, text)
            if verification is not None:
                verifications += 1
                if verifications > MAX_VERIFY_ROUNDS:
                    raise DownloadError(
                        f"more than {MAX_VERIFY_ROUNDS} verification pages starting at {url}"
                    )
                current = await _pass_node_verification(client, current, verification)
                continue
            raise _html_error(text)
        return response, current


def _is_html(response: httpx.Response) -> bool:
    media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
    return media_type == "text/html"


def _html_error(text: str) -> DownloadError:
    """Describe an HTML body served in place of a file."""
    for marker in _ERROR_MARKERS:
        if marker in text:
            return DownloadError(f"server answered with the error page {marker!r}")
    return DownloadError("server answered with an HTML page instead of the file")


def _expected_size(response: httpx.Response, offset: int) -> int | None:
    if response.status_code == 206:
        match = _CONTENT_RANGE_TOTAL.search(response.headers.get("content-range", ""))
        if match:
            return int(match.group(1))
    length = response.headers.get("content-length", "")
    if length.isdigit():
        return offset + int(length)
    return None


def _looks_complete(actual: int, expected: int | None, slack: int) -> bool:
    """Whether an existing file of *actual* bytes is plausibly the whole file.

    *expected* is Lanzou's rounded display size and *slack* the rounding bound
    reported by :func:`lanzou_dl.share.size_slack`.  Only a finished download
    ever gets the final name, so this guards against a previous run being
    interrupted at the rename, not against a truncated download; ``.part``
    files are resumed instead of trusted.
    """
    if actual <= 0:
        return False
    if expected is None:
        return True
    return abs(actual - expected) <= slack
