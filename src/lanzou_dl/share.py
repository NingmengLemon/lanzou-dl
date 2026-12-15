"""Lanzou share-page logic: list a folder share and resolve per-file URLs.

A folder share (``/bXXXXXXX``, ``/s/XXXX``) publishes its file list through
``POST /filemoreajax.php`` in pages of 50, and each row carries a file id that
already embeds the folder authorisation as a ``?webpage=`` token.

Turning a file id into a download is then two hops: the file page embeds an
``/fn?`` iframe that publishes a sign, and posting that sign to
``apifile.woozooo.com/ajaxfile.php`` returns a short-lived direct URL.  Lanzou
serves two variants of the ``/fn`` page, so the request is read from the page's
own ``$.ajax`` call rather than from a named variable that only one variant
declares.

A bare single-file share (``/iXXXXXXX`` with no token) is handled too, but only
when its page offers the same ``/fn`` handshake.  When it instead shows its own
password prompt, Lanzou rejects the folder password there; see
:data:`_BARE_FILE_HINT`.
"""

from __future__ import annotations

import html as html_module
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx

from .client import Client, LanzouError
from .jsparse import (
    FIRST_AJAX,
    PageFormatError,
    ajax_data,
    ajax_url,
    js_var,
)

#: Lanzou returns at most this many rows per ``filemoreajax.php`` call.
PAGE_SIZE = 50

#: Hard stop so a misbehaving endpoint cannot loop forever.
MAX_PAGES = 200

_FN_RE = re.compile(r"""["'](/fn\?[^"']+)["']""")
_TAG_RE = re.compile(r"<[^>]+>")
_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.DOTALL | re.IGNORECASE)
_SIZE_RE = re.compile(r"([\d.]+)\s*([KMG]?)", re.IGNORECASE)
#: The page writes a full-width colon before the size, so the pattern must too.
_PAGE_SIZE_RE = re.compile(r"大小：\s*([\d.]+\s*[KMG]?)")  # noqa: RUF001 - site text

_SIZE_FACTORS = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3}

#: Fields the folder listing page declares but does not initialise (``var pwd;``)
#: or that this tool always supplies itself (``pg``).
_FOLDER_REPLACED_FIELDS = frozenset({"pg", "pwd"})

#: The password field name differs between the two single-file page variants.
_PASSWORD_FIELDS = ("pwd", "p")

_PASSWORD_MARKERS = ("密码",)

_BARE_FILE_HINT = (
    "this bare /iXXXX page shows its own password prompt, which asks for that file's "
    "提取码 rather than the password of any folder the file sits in; pass the one shown "
    "beside the file link, or use the folder link (/bXXXX) so the listing carries the "
    "authorisation instead"
)


class SharePasswordError(LanzouError):
    """The share rejects the supplied password."""


@dataclass(frozen=True)
class ShareRef:
    """A parsed share link."""

    host: str
    share_id: str
    url: str
    password_from_url: str | None = None


@dataclass(frozen=True)
class DownloadTarget:
    """A resolved, short-lived direct download URL."""

    url: str
    #: The real filename as reported by the handshake; empty when not given.
    name: str = ""


@dataclass(frozen=True)
class RemoteFile:
    """One downloadable entry of a share."""

    name: str
    file_id: str
    size_text: str = ""
    size_bytes: int | None = None
    #: How far ``size_bytes`` may be from the real size; see :func:`size_slack`.
    size_slack: int = 0


def parse_share_url(raw: str) -> ShareRef:
    """Accept ``host/path``, ``https://host/path`` and strip any query."""
    raw = raw.strip()
    if not raw:
        raise ValueError("empty share link")
    if "://" not in raw:
        raw = "https://" + raw

    parsed = urlparse(raw)
    host = parsed.hostname
    path = parsed.path.strip("/")
    if not host or not path:
        raise ValueError(f"cannot read a share id out of {raw!r}")

    password: str | None = None
    for key in ("pwd", "password"):
        match = re.search(rf"(?:^|&){key}=([^&]+)", parsed.query)
        if match:
            password = match.group(1)
            break

    return ShareRef(
        host=host,
        share_id=path,
        url=f"https://{host}/{path}",
        password_from_url=password,
    )


def parse_size(text: str) -> int | None:
    """Turn Lanzou's display size (``"1.5 M"``) into bytes, best effort."""
    parsed = _parse_size_parts(text)
    return None if parsed is None else parsed[0]


def size_slack(text: str) -> int:
    """How far the displayed size of *text* can be from the real file size.

    Lanzou prints one decimal place (``"1.5 M"``, ``"310.4 K"``), so the real
    size can be up to one unit of the last digit away, i.e. ``0.1 * 1 KiB`` for
    a ``K`` figure.  That bound is what makes the "already downloaded" check as
    tight as the source data allows; it cannot be tightened without another
    round trip.  A 1 KiB floor covers unit roll-over such as ``1023.9 K`` being
    printed as ``1.0 M``.
    """
    parsed = _parse_size_parts(text)
    if parsed is None:
        return 0
    _, factor = parsed
    return max(1024, int(0.1 * factor))


def _parse_size_parts(text: str) -> tuple[int, int] | None:
    """Return ``(bytes, unit_bytes)`` for a display size."""
    match = _SIZE_RE.search(text or "")
    if not match:
        return None
    try:
        value = float(match.group(1))
    except ValueError:
        return None
    factor = _SIZE_FACTORS[match.group(2).upper()]
    return int(value * factor), factor


def _clean_name(raw: str) -> str:
    return html_module.unescape(_TAG_RE.sub("", raw or "")).strip()


def _page_title(body: str) -> str | None:
    match = _TITLE_RE.search(body)
    if not match:
        return None
    title = html_module.unescape(match.group(1)).strip()
    for suffix in (" - 蓝奏云", "- 蓝奏云"):
        if title.endswith(suffix):
            title = title[: -len(suffix)].strip()
    return title or None


def _page_size_text(body: str) -> str:
    """Read the ``大小`` line a single-file page shows."""
    match = _PAGE_SIZE_RE.search(body)
    return match.group(1).strip() if match else ""


async def load_share(client: Client, ref: ShareRef) -> str:
    """Fetch the share page body."""
    response = await client.request("GET", ref.url)
    if response.status_code != 200:
        raise LanzouError(f"share page returned HTTP {response.status_code}: {ref.url}")
    return response.text


async def list_files(
    client: Client, ref: ShareRef, password: str | None = None
) -> list[RemoteFile]:
    """Return every file of *ref*, whichever share shape it is."""
    body = await load_share(client, ref)
    if "filemoreajax.php" in body:
        return await _list_folder(client, ref, body, password)
    return [await _read_single_file(client, ref, body, password)]


async def _read_single_file(
    client: Client, ref: ShareRef, body: str, password: str | None
) -> RemoteFile:
    """Build the single entry of a one-file share.

    The page itself only names the file generically (``文件``) when a password
    prompt is in the way, so the name is taken from the download handshake that
    must happen anyway.  That costs one extra resolve for single-file shares.
    """
    if "/fn?" not in body and FIRST_AJAX not in body:
        raise PageFormatError(
            "the share page is neither a folder listing nor a single-file page; "
            "the link may have expired or the layout changed"
        )
    try:
        target = await _resolve(client, ref, ref.share_id, password)
    except SharePasswordError as exc:
        raise SharePasswordError(f"{exc}; {_BARE_FILE_HINT}") from exc
    size_text = _page_size_text(body)
    name = target.name or _page_title(body) or ref.share_id
    return RemoteFile(
        name=name,
        file_id=ref.share_id,
        size_text=size_text,
        size_bytes=parse_size(size_text),
        size_slack=size_slack(size_text),
    )


async def _list_folder(
    client: Client, ref: ShareRef, body: str, password: str | None
) -> list[RemoteFile]:
    params = ajax_data(body, marker="filemoreajax.php", skip=_FOLDER_REPLACED_FIELDS)
    fid = params.get("fid")
    if not fid:
        raise PageFormatError("the folder page does not publish a share id (`fid`)")
    endpoint = f"https://{ref.host}/filemoreajax.php?file={fid}"
    headers = {"Referer": ref.url, "X-Requested-With": "XMLHttpRequest"}

    payload = {**params, "pwd": password or ""}

    files: list[RemoteFile] = []
    for page in range(1, MAX_PAGES + 1):
        response = await client.request(
            "POST", endpoint, data={**payload, "pg": str(page)}, headers=headers
        )
        result = _json_or_raise(response, f"filemoreajax.php (page {page})")

        status = str(result.get("zt"))
        if status == "2":
            break
        if status == "3":
            raise SharePasswordError(
                f"the share rejected the password: {result.get('info') or 'wrong password'}"
            )
        if status != "1":
            raise LanzouError(
                f"filemoreajax.php refused page {page}: {result.get('info') or result}"
            )

        items = result.get("text")
        if not isinstance(items, list):
            raise LanzouError(f"unexpected file list payload on page {page}: {items!r}")

        files.extend(_entries_to_files(items))
        if len(items) < PAGE_SIZE:
            break
    else:
        raise LanzouError(f"stopped after {MAX_PAGES} listing pages, the listing looks unbounded")

    return files


def _entries_to_files(items: list[object]) -> list[RemoteFile]:
    files: list[RemoteFile] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        file_id = str(item.get("id") or "")
        # "-1" is a placeholder row; promoted rows (t != 0) point outside the share.
        if not file_id or file_id == "-1" or str(item.get("t", "0")) != "0":
            continue
        if file_id.startswith(("http://", "https://")):
            continue
        size_text = str(item.get("size") or "").strip()
        files.append(
            RemoteFile(
                name=_clean_name(str(item.get("name_all") or "")) or file_id,
                file_id=file_id,
                size_text=size_text,
                size_bytes=parse_size(size_text),
                size_slack=size_slack(size_text),
            )
        )
    return files


async def resolve_download_url(
    client: Client, ref: ShareRef, remote: RemoteFile, password: str | None = None
) -> str:
    """Walk the sign handshake and return the short-lived direct URL."""
    return (await _resolve(client, ref, remote.file_id, password)).url


async def _resolve(
    client: Client, ref: ShareRef, file_id: str, password: str | None
) -> DownloadTarget:
    """Turn a file page into a direct download URL.

    A file page reached through a folder share carries a ``?webpage=`` token
    that stands in for the password, and hands out an ``/fn?`` iframe holding
    the sign.  A standalone single-file share has no token, so it either does
    the same or shows a password prompt whose ``$.ajax`` call carries the sign
    directly.  Both end at ``ajaxfile.php`` with the same request shape.
    """
    page_url = f"https://{ref.host}/{file_id}"
    page = await client.request(
        "GET", page_url, headers={"Referer": ref.url, "X-Requested-With": "XMLHttpRequest"}
    )
    if page.status_code != 200:
        raise LanzouError(f"file page returned HTTP {page.status_code}: {page_url}")

    frame = _FN_RE.search(page.text)
    if frame is None:
        body, referer = page.text, page_url
    else:
        referer = urljoin(page_url, html_module.unescape(frame.group(1)))
        fn_page = await client.request("GET", referer, headers={"Referer": page_url})
        body = fn_page.text
        fid = js_var(page.text, "fid")
        if fid and fid not in body:
            raise LanzouError(
                f"the /fn page does not belong to file {fid} (it was probably requested "
                f"with a stale or foreign token)"
            )

    params = ajax_data(body, marker=FIRST_AJAX)
    for field in _PASSWORD_FIELDS:
        if field in params:
            params[field] = password or ""
            break
    # The page may inline an absolute endpoint or a relative one such as
    # `/ajaxfiles.php?file=...`; a browser resolves the latter against the
    # document URL, so do the same instead of handing httpx a bare path.
    endpoint = urljoin(referer, _fn_endpoint(body))

    response: httpx.Response
    async with client.resolve_gate:
        response = await client.request(
            "POST",
            endpoint,
            data=params,
            headers={"Referer": referer, "X-Requested-With": "XMLHttpRequest"},
        )
    result = _json_or_raise(response, _endpoint_label(endpoint))

    if str(result.get("zt")) != "1":
        info = str(result.get("inf") or result.get("info") or result)
        if any(marker in info for marker in _PASSWORD_MARKERS):
            raise SharePasswordError(f"the share rejected the password: {info}")
        raise LanzouError(f"{_endpoint_label(endpoint)} refused the request: {info}")

    dom = str(result.get("dom") or "")
    token = str(result.get("url") or "")
    if not dom or not token:
        raise LanzouError(f"{_endpoint_label(endpoint)} returned no download target")

    suffix = ""
    for name in ("down_3", "down_1", "lanosso"):
        suffix = js_var(body, name) or ""
        if suffix:
            break
    return DownloadTarget(url=f"{dom}/file/{token}{suffix}", name=str(result.get("inf") or ""))


def _fn_endpoint(fn_body: str) -> str:
    """Find the signing endpoint of a ``/fn`` page, as the page wrote it.

    Lanzou serves several variants of this page. They differ in whether the
    endpoint is absolute or relative, in whether a ``domain1`` variable exists
    at all, and in whether the script is called ``ajaxfile.php`` or
    ``ajaxfiles.php``. Reading the ``$.ajax`` call covers all of them, so the
    result can be a relative path and the caller resolves it against the page.
    """
    try:
        return ajax_url(fn_body, marker=FIRST_AJAX)
    except PageFormatError:
        for name in ("domain1", "domain2"):
            value = js_var(fn_body, name)
            if value:
                return value
        raise


def _endpoint_label(endpoint: str) -> str:
    """Name the signing script for error messages, whatever variant it is."""
    return urlparse(endpoint).path.rsplit("/", 1)[-1] or "the signing endpoint"


def _json_or_raise(response: httpx.Response, what: str) -> dict[str, object]:
    """Parse a JSON reply, or fail with enough of the body to diagnose it.

    Lanzou answers under load with an HTML notice instead of the expected JSON;
    a bare "not JSON" would hide which notice it was.
    """
    try:
        result = response.json()
    except ValueError as exc:
        snippet = re.sub(r"\s+", " ", response.text)[:200]
        raise LanzouError(
            f"{what} returned HTTP {response.status_code} "
            f"{response.headers.get('content-type', '?')} instead of JSON: {snippet!r}"
        ) from exc
    if not isinstance(result, dict):
        raise LanzouError(f"{what} returned JSON that is not an object: {result!r}")
    return result
