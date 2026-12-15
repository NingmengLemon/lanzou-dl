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
from .share import RemoteFile, ShareRef, resolve_download_url

CHUNK_SIZE = 1 << 16

#: A download link is a short-lived token, so re-resolving is cheaper than
#: guessing how long it stays valid.
MAX_REDIRECTS = 10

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

    response, final_url = await _follow_redirects(client, url, headers)

    try:
        if response.status_code == 416 and offset:
            # The leftover part is already the whole file; let the size check decide.
            raise DownloadError(f"resume range rejected (HTTP 416) for {final_url}")
        if response.status_code not in (200, 206):
            raise DownloadError(f"HTTP {response.status_code} for {final_url}")

        if offset and response.status_code == 200:
            offset = 0  # the server ignored Range and restarted from scratch

        expected = _expected_size(response, offset)
        media_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type == "text/html":
            await _reject_error_page(response)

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


async def _follow_redirects(
    client: Client, url: str, headers: dict[str, str]
) -> tuple[httpx.Response, str]:
    for _ in range(MAX_REDIRECTS):
        response = await client.open_stream("GET", url, headers=headers)
        if response.status_code not in (301, 302, 303, 307, 308):
            return response, url
        location = response.headers.get("location")
        await response.aclose()
        if not location:
            raise DownloadError(f"HTTP {response.status_code} without a Location header: {url}")
        url = urljoin(url, location)
    raise DownloadError(f"more than {MAX_REDIRECTS} redirects starting at {url}")


async def _reject_error_page(response: httpx.Response) -> None:
    """Turn an HTML body served in place of a file into a clear error."""
    body = await response.aread()
    text = body.decode("utf-8", "replace")
    for marker in _ERROR_MARKERS:
        if marker in text:
            raise DownloadError(f"server answered with the error page {marker!r}")
    raise DownloadError("server answered with an HTML page instead of the file")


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
