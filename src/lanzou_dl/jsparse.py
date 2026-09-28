"""Minimal readers for the inline JavaScript that Lanzou pages use to drive XHR.

Every Lanzou page we care about publishes its request as an inline ``$.ajax``
call: a ``url : ...`` line plus a ``data : { 'k': v, ... }`` object literal,
with the varying parts kept in ``var`` declarations above it.  None of that is
HTML, so an HTML parser is the wrong tool; these helpers read those shapes and
fail loudly when something is missing.

Reading the page's own call rather than a named variable matters: Lanzou serves
more than one variant of the ``/fn`` page, and only some of them publish a
``domain1`` variable.  All of them inline the endpoint in the ``$.ajax`` call.
"""

from __future__ import annotations

import re
from collections.abc import Iterator

_URL_RE = re.compile(r"\burl\s*:\s*(?P<value>[^,\n]+)")
_DATA_RE = re.compile(r"data\s*:\s*\{(?P<body>[^{}]*)\}", re.DOTALL)
_FIELD_RE = re.compile(r"['\"]?(?P<key>\w+)['\"]?\s*:\s*(?P<value>[^,\n]+)")
_IDENTIFIER_RE = re.compile(r"^[A-Za-z_$][\w$]*$")
_SCRIPT_RE = re.compile(r"<script\b[^>]*>(?P<body>.*?)</script\s*>", re.DOTALL | re.IGNORECASE)

#: The first ``$.ajax`` on a page is always the one that does the real work.
FIRST_AJAX = "$.ajax"


class PageFormatError(ValueError):
    """A page did not contain the structure this tool knows how to read."""


def _unquote(token: str) -> str:
    token = token.strip()
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        return token[1:-1].replace("\\'", "'").replace('\\"', '"')
    return token


def _script_text(html: str) -> str:
    """Concatenate the inline ``<script>`` bodies, or the whole page if there are none."""
    bodies = [match.group("body") for match in _SCRIPT_RE.finditer(html)]
    return "\n".join(bodies) if bodies else html


def _code_positions(text: str) -> Iterator[tuple[int, int]]:
    """Yield ``(index, brace_depth)`` for every position that is real code.

    Comments and quoted strings are skipped entirely, so an assignment that
    only appears inside a comment or a string literal is never seen, and braces
    inside strings (Lanzou embeds HTML fragments in them) never change depth.
    Regex literals are not recognised; the pages read here contain none.
    """
    depth = 0
    quote = ""
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if text.startswith("//", index):
            newline = text.find("\n", index)
            index = len(text) if newline < 0 else newline + 1
            continue
        if text.startswith("/*", index):
            end = text.find("*/", index)
            index = len(text) if end < 0 else end + 2
            continue
        if char == "{":
            depth += 1
            index += 1
            continue
        if char == "}":
            depth = max(0, depth - 1)
            index += 1
            continue
        yield index, depth
        index += 1


def _read_value(text: str, start: int) -> str:
    """Read an assignment value up to its terminating ``;``, respecting strings."""
    quote = ""
    index = start
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 2
                continue
            if char == quote:
                quote = ""
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == ";":
            return _unquote(text[start:index])
        index += 1
    return _unquote(text[start:])


def _find_assignments(text: str, name: str) -> list[tuple[int, str]]:
    """Return ``(brace_depth, value)`` for every ``var <name> = <value>;``."""
    prefix = re.compile(rf"var\s+{re.escape(name)}\s*=\s*")
    found: list[tuple[int, str]] = []
    for index, depth in _code_positions(text):
        if index and (text[index - 1].isalnum() or text[index - 1] in "_$"):
            continue  # tail of a longer identifier such as `myvar`
        match = prefix.match(text, index)
        if match is not None:
            found.append((depth, _read_value(text, match.end())))
    return found


def js_var(html: str, name: str) -> str | None:
    """Return the effective value of ``var <name>``, or ``None``.

    Two shapes on these pages need distinguishing, and both follow from real
    JavaScript scoping:

    * ``var x = ''; ... var x = 'real';`` in the same scope, where the later
      assignment wins (this is how the sign of the single-file page is set);
    * ``var kdns = 1; if (...) { var kdns = 0; }``, where the nested assignment
      is conditional and this tool cannot evaluate the condition.

    So the shallowest assignment wins, and among equally shallow ones the last.
    ``var pwd;`` (a declaration with no initialiser) does not match at all.
    """
    best: tuple[int, str] | None = None
    for depth, value in _find_assignments(_script_text(html), name):
        if best is None or depth <= best[0]:
            best = (depth, value)
    return None if best is None else best[1]


def _region(html: str, marker: str | None) -> str:
    if marker is None:
        return html
    index = html.find(marker)
    if index < 0:
        raise PageFormatError(f"marker {marker!r} not present in the page")
    return html[index:]


def _resolve(html: str, token: str, description: str) -> str:
    """Return *token* as a literal, following a bare identifier to its ``var``."""
    token = token.strip()
    if not _IDENTIFIER_RE.match(token):
        return _unquote(token)
    resolved = js_var(html, token)
    if resolved is None:
        raise PageFormatError(f"{description} points at undefined variable '{token}'")
    return resolved


def ajax_url(html: str, marker: str | None = None) -> str:
    """Read the ``url : ...`` of the ajax call as an absolute endpoint."""
    match = _URL_RE.search(_region(html, marker))
    if match is None:
        raise PageFormatError("no `url : ...` line found in the page")
    return _resolve(html, match.group("value"), "the ajax url")


def ajax_data(
    html: str, marker: str | None = None, skip: frozenset[str] = frozenset()
) -> dict[str, str]:
    """Read a ``data : { ... }`` object literal as a mapping.

    A bare identifier value is replaced by the ``var`` it points at, so
    ``'t':iblzfz`` resolves to the value of ``var iblzfz``.  A quoted value is
    always taken literally, even when it happens to look like an identifier
    (``puid`` is a bare base64 blob with no punctuation at all).

    Pages can hold several ``data : { ... }`` literals (a folder page has one
    for the listing and another for the "save to my drive" button), so pass
    *marker* to pick the one that follows a given line.  Keys in *skip* are
    dropped without being resolved, which matters for fields the caller always
    replaces, such as ``pwd``; the folder page declares ``var pwd;`` with no
    value, so resolving it would fail.
    """
    match = _DATA_RE.search(_region(html, marker))
    if match is None:
        raise PageFormatError("no `data : { ... }` object literal found in the page")

    fields: dict[str, str] = {}
    for field in _FIELD_RE.finditer(match.group("body")):
        key = field.group("key")
        if key in skip:
            continue
        fields[key] = _resolve(html, field.group("value"), f"field '{key}'")

    if not fields:
        raise PageFormatError("the `data : { ... }` object literal was empty")
    return fields
