"""Unit tests. Network behaviour is exercised by the end-to-end run instead."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from urllib.parse import urljoin

import httpx
import pytest

from lanzou_dl import acw
from lanzou_dl.client import Throttle, _absolute, _decoded_headers
from lanzou_dl.downloader import plan_paths, safe_filename
from lanzou_dl.jsparse import FIRST_AJAX, PageFormatError, ajax_data, ajax_url, js_var
from lanzou_dl.share import (
    RemoteFile,
    _entries_to_files,
    _fn_endpoint,
    parse_share_url,
    parse_size,
    size_slack,
)

FIXTURES = Path(__file__).parent / "fixtures"

# ``arg1`` values below came from live Lanzou responses; the first cookie was
# cross-checked against running the site's own challenge script in Node.
LIVE_CHALLENGES = [
    ("E0C98A0B7601E655D67961FADD26BD3D8DAA5C13", "6aba928c67f65219d8b517c856de6409ff46d66f"),
]


@pytest.mark.parametrize(("arg1", "expected"), LIVE_CHALLENGES)
def test_solve_matches_live_challenge(arg1: str, expected: str) -> None:
    assert acw.solve(arg1) == expected


def test_unsbox_is_a_permutation() -> None:
    assert sorted(acw.PERMUTATION) == list(range(1, len(acw.PERMUTATION) + 1))
    assert acw.solve("0" * 40) == "".join(
        f"{int(acw.KEY[i : i + 2], 16) ^ int(acw.unsbox('0' * 40)[i : i + 2], 16):02x}"
        for i in range(0, 40, 2)
    )


def test_solve_rejects_wrong_length() -> None:
    with pytest.raises(acw.ChallengeError):
        acw.solve("ABCD")


def test_challenge_detection() -> None:
    body = "<html><script>var arg1='E0C98A0B7601E655D67961FADD26BD3D8DAA5C13';acw_sc__v2</script>"
    assert acw.looks_like_challenge(body)
    assert not acw.looks_like_challenge("<html><script>var arg1='AB';</script>")


def test_js_var_reads_literals_and_ignores_declarations() -> None:
    html = "var a = 'x'; var b = 12; var c; var d = 'has \\'quote\\'';"
    assert js_var(html, "a") == "x"
    assert js_var(html, "b") == "12"
    assert js_var(html, "c") is None
    assert js_var(html, "d") == "has 'quote'"


def test_js_var_prefers_the_last_assignment_in_the_same_scope() -> None:
    """Lanzou writes `var isngis = '';` before the real value; the real one wins."""
    html = "<script>\nvar isngis = '';\nvar isngis = 'CW9WaFxt';\n</script>"
    assert js_var(html, "isngis") == "CW9WaFxt"


def test_js_var_prefers_the_shallow_assignment_over_a_conditional_one() -> None:
    """`var kdns = 1; if (...) { var kdns = 0; }` must keep the unconditional 1."""
    html = "<script>\nvar kdns = 1;\nif (typeof(x)=='undefined'){\n  var kdns = 0;\n}\n</script>"
    assert js_var(html, "kdns") == "1"


def test_js_var_ignores_braces_and_semicolons_inside_strings() -> None:
    html = "<script>\nvar a = 'x; { }';\nvar b = 'y';\n</script>"
    assert js_var(html, "a") == "x; { }"
    assert js_var(html, "b") == "y"


def test_js_var_ignores_commented_out_assignments() -> None:
    html = "<script>\nvar sign = 'real';\n// var sign = 'stale';\n</script>"
    assert js_var(html, "sign") == "real"


def test_ajax_data_resolves_identifiers_and_picks_the_marker() -> None:
    html = """
    <script>
      var token = '1790612674';
      $.ajax({ url: '/filemoreajax.php?file=1', data : { 'lx':2, 'fid':13627453, 't':token } });
      $.ajax({ url: '/savep.php', data : { 'action':'save' } });
    </script>
    """
    fields = ajax_data(html, marker="filemoreajax.php")
    assert fields == {"lx": "2", "fid": "13627453", "t": "1790612674"}


def test_ajax_data_without_marker_takes_the_first_literal() -> None:
    assert ajax_data("<script>data : { 'a':'1' }; data : { 'b':'2' };</script>") == {"a": "1"}


def test_ajax_data_reports_missing_marker() -> None:
    with pytest.raises(PageFormatError):
        ajax_data("<script>data : { 'a':'1' };</script>", marker="nope")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1.5 M", 1572864), ("310.4 K", 317849), ("1.0 M", 1048576), ("", None), ("n/a", None)],
)
def test_parse_size(text: str, expected: int | None) -> None:
    assert parse_size(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [("1.5 M", 104857), ("310.4 K", 1024), ("2.0 G", 107374182), ("n/a", 0)],
)
def test_size_slack_is_one_unit_of_the_last_digit(text: str, expected: int) -> None:
    assert size_slack(text) == expected


def test_size_slack_covers_the_displayed_size_error() -> None:
    """Real sizes observed from the live share must all fall inside the bound."""
    observed = [
        ("1.5 M", 1606376),
        ("1.9 M", 1945868),
        ("1.0 M", 1072696),
        ("1.3 M", 1397460),
        ("2.0 M", 2075755),
        ("2.3 M", 2415129),
    ]
    for text, actual in observed:
        assert abs(actual - parse_size(text)) <= size_slack(text), text


@pytest.mark.parametrize(
    ("raw", "host", "share_id"),
    [
        ("https://example.invalid/b0demo123", "example.invalid", "b0demo123"),
        ("example.invalid/b0demo123", "example.invalid", "b0demo123"),
        ("https://example.invalid/s/abc123", "example.invalid", "s/abc123"),
        ("https://example.invalid/b0demo123?pwd=demo", "example.invalid", "b0demo123"),
        ("https://example.invalid/", "example.invalid", None),
    ],
)
def test_parse_share_url(raw: str, host: str, share_id: str | None) -> None:
    if share_id is None:
        with pytest.raises(ValueError):
            parse_share_url(raw)
        return
    ref = parse_share_url(raw)
    assert ref.host == host
    assert ref.share_id == share_id


def test_parse_share_url_reads_password_from_query() -> None:
    ref = parse_share_url("https://example.invalid/b0demo123?pwd=demo")
    assert ref.password_from_url == "demo"
    assert parse_share_url("https://example.invalid/b0demo123").password_from_url is None


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a/b:c*d?.gif", "a_b_c_d_.gif"),
        ("trailing.  ", "trailing"),
        ("con.txt", "_con.txt"),
        ("..", "unnamed"),
        ("", "unnamed"),
    ],
)
def test_safe_filename(raw: str, expected: str) -> None:
    assert safe_filename(raw) == expected


def test_safe_filename_keeps_extensions_when_truncating() -> None:
    name = safe_filename("x" * 400 + ".gif")
    assert len(name) <= 200
    assert name.endswith(".gif")


def test_rebuilding_a_buffered_response_drops_encoding_headers() -> None:
    """The buffered body is already decompressed, so httpx must not decode it again."""
    headers = httpx.Headers(
        {
            "content-type": "text/html; charset=utf-8",
            "content-encoding": "gzip",
            "content-length": "12",
            "x-keep": "yes",
        }
    )
    rebuilt = httpx.Response(200, headers=_decoded_headers(headers), content=b"<html></html>")
    assert "content-encoding" not in rebuilt.headers
    # httpx recomputes content-length from the body we hand it; the stale "12" is gone.
    assert rebuilt.headers["content-length"] == "13"
    assert rebuilt.headers["x-keep"] == "yes"
    assert rebuilt.text == "<html></html>"


def test_ajax_data_keeps_quoted_values_literal() -> None:
    """``puid`` is a bare base64 blob; quotes, not punctuation, decide the type."""
    html = """
    <script>
      $.ajax({ url: '/filemoreajax.php?file=1', data : {
        'fid':13627453,
        'puid':'BTEAYg5qBWlRNgFjCm8ALAdsDjxSNFFj',
        'pg':pgs,
        'pwd':pwd
      } });
    </script>
    """
    fields = ajax_data(html, marker="filemoreajax.php", skip=frozenset({"pg", "pwd"}))
    assert fields == {"fid": "13627453", "puid": "BTEAYg5qBWlRNgFjCm8ALAdsDjxSNFFj"}


def test_ajax_data_reports_genuinely_missing_variable() -> None:
    html = "<script>$.ajax({ url: '/x.php', data : { 'a':nope } });</script>"
    with pytest.raises(PageFormatError, match="undefined variable"):
        ajax_data(html, marker="/x.php")


def test_fn_page_with_domain1_variable() -> None:
    """The common /fn variant declares domain1 and inlines the same endpoint."""
    body = (FIXTURES / "fn_with_domain1.html").read_text(encoding="utf-8")
    assert js_var(body, "domain1") is not None
    assert _fn_endpoint(body) == js_var(body, "domain1")
    fields = ajax_data(body, marker=FIRST_AJAX)
    assert fields["action"] == "downprocess"
    assert fields["signs"] == fields["websignkey"]
    assert fields["websign"] == "2"
    assert fields["kd"] == "1"


@pytest.mark.parametrize("fixture", ["fn_kweb.html", "fn_kweb_variant.html"])
def test_fn_page_without_domain1_variable(fixture: str) -> None:
    """The other /fn variant has no domain1 at all, only the inline ajax url."""
    body = (FIXTURES / fixture).read_text(encoding="utf-8")
    assert js_var(body, "domain1") is None
    assert "var kweb" in body
    endpoint = _fn_endpoint(body)
    assert endpoint.startswith("https://apifile.woozooo.com/ajaxfile.php?file=")
    fields = ajax_data(body, marker=FIRST_AJAX)
    assert fields["action"] == "downprocess"
    assert fields["kd"] == "1"


def test_fn_page_with_a_relative_endpoint() -> None:
    """A third variant names a relative `ajaxfiles.php` and no domain1 at all."""
    body = (FIXTURES / "fn_relative_ajaxfiles.html").read_text(encoding="utf-8")
    assert js_var(body, "domain1") is None
    endpoint = _fn_endpoint(body)
    assert endpoint == "/ajaxfiles.php?file=123450004"
    # Left relative it reaches httpx as a bare path, which urllib rejects with a
    # ValueError traceback; the caller resolves it against the page instead.
    assert urljoin("https://example.invalid/fn?abc", endpoint) == (
        "https://example.invalid/ajaxfiles.php?file=123450004"
    )
    fields = ajax_data(body, marker=FIRST_AJAX)
    assert fields["action"] == "downprocess"
    assert fields["websign"] == ""
    assert fields["ves"] == "1"


def test_ajax_url_follows_an_identifier() -> None:
    html = "<script>var ep='/x.php'; $.ajax({ url : ep, data : { 'a':'1' } });</script>"
    assert ajax_url(html, marker=FIRST_AJAX) == "/x.php"


@pytest.mark.parametrize("bad", ["/ajaxfiles.php?file=1", "ajaxfiles.php", "", "ftp://x/y"])
def test_relative_or_unsupported_urls_are_refused_with_a_message(bad: str) -> None:
    """Anything that gets this far is a bug, but it must not be a raw traceback."""
    from lanzou_dl.client import LanzouError

    with pytest.raises(LanzouError, match="absolute http"):
        _absolute(bad)


def test_absolute_urls_pass_through_unchanged() -> None:
    url = "https://example.invalid/ajaxfiles.php?file=123450004"
    assert _absolute(url) == url


def test_single_file_password_page_fixture() -> None:
    """The bare single-file page poses its own password; the sign is a re-assignment."""
    body = (FIXTURES / "single_file_pwd.html").read_text(encoding="utf-8")
    assert "/fn?" not in body
    # The empty placeholder comes first, so a naive first-match would read ''.
    assert body.index("var isngis = '';") < body.index("var isngis = 'REDACTED';")
    assert js_var(body, "isngis") == "REDACTED"
    assert js_var(body, "kdns") == "1"
    fields = ajax_data(body, marker=FIRST_AJAX)
    assert fields["action"] == "downprocess"
    assert fields["sign"] == "REDACTED"
    # The page fills this in from the input box, so the caller must override it.
    assert "p" in fields
    assert ajax_url(body, marker=FIRST_AJAX).startswith(
        "https://apifile.woozooo.com/ajaxfile.php?file="
    )


async def test_throttle_spaces_concurrent_callers() -> None:
    """Resolves must be spaced out: Lanzou answers bursts of ajaxfile.php with 409."""
    gate = Throttle(0.05)
    started = time.monotonic()

    async def call() -> None:
        async with gate:
            pass

    await asyncio.gather(*(call() for _ in range(5)))
    # Five slots at 50 ms each take at least 200 ms between first entry and last.
    assert time.monotonic() - started >= 0.2


async def test_throttle_with_zero_interval_does_not_sleep() -> None:
    gate = Throttle(0)
    started = time.monotonic()
    async with gate:
        pass
    assert time.monotonic() - started < 0.05


def test_folder_page_fixture() -> None:
    """The listing page publishes every filemoreajax.php field inline."""
    body = (FIXTURES / "folder_pwd.html").read_text(encoding="utf-8")
    fields = ajax_data(body, marker="filemoreajax.php", skip=frozenset({"pg", "pwd"}))
    assert fields["lx"] == "2"
    assert fields["fid"].isdigit()
    assert fields["rep"] == "0"
    assert fields["up"] == "1"
    assert fields["ls"] == "1"
    # uid, puid and the anti-abuse tokens are redacted in the fixture, and `t`/`k`
    # resolve to those redacted vars rather than to junk.
    assert fields["uid"] == "REDACTED"
    assert fields["puid"] == "REDACTED"
    assert fields["t"] == "REDACTED"
    assert fields["k"] == "REDACTED"
    # `pg` and `pwd` are supplied by the caller, and `var pwd;` has no value to read.
    assert "pg" not in fields
    assert "pwd" not in fields


def test_entries_to_files_skips_rows_that_are_not_files() -> None:
    items: list[object] = [
        {"id": "iAAA?webpage=x", "name_all": "keep.gif", "size": "1.0 M", "t": 0},
        {"id": "-1", "name_all": "placeholder", "size": "1 K", "t": 0},
        {"id": "https://ad.example/x", "name_all": "external", "size": "1 K", "t": 0},
        {"id": "iBBB", "name_all": "promoted<em>推广</em>", "size": "1 K", "t": 1},
        "not a dict",
    ]
    files = _entries_to_files(items)
    assert [remote.name for remote in files] == ["keep.gif"]
    assert files[0].file_id == "iAAA?webpage=x"
    assert files[0].size_bytes == 1048576
    assert files[0].size_slack == 104857


def test_plan_paths_disambiguates_duplicates(tmp_path) -> None:
    files = [
        RemoteFile(name="same.gif", file_id="a"),
        RemoteFile(name="same.gif", file_id="b"),
        RemoteFile(name="Same.GIF", file_id="c"),
    ]
    paths = plan_paths(files, tmp_path)
    assert [p.name for p in paths] == ["same.gif", "same (2).gif", "Same (3).GIF"]
    assert len({p.name.casefold() for p in paths}) == 3
