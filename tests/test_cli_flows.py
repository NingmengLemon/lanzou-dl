"""End-to-end runs of the CLI with the network stubbed out.

These exercise the whole argument-to-report path, which is where a flag can
silently stop being honoured: the unit tests around each piece still pass while
the wiring between them does not.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import lanzou_dl.cli as cli
from lanzou_dl.cli import EXIT_OK, main
from lanzou_dl.downloader import FileResult
from lanzou_dl.report import Report
from lanzou_dl.share import RemoteFile

SHARE = "https://example.invalid/b0demo123"
FILES = [
    RemoteFile(name="a.gif", file_id="iAAA", size_text="1.0 K", size_bytes=1024, size_slack=1024),
    RemoteFile(name="b.gif", file_id="iBBB", size_text="2.0 K", size_bytes=2048, size_slack=1024),
]


class _StubClient:
    """Stands in for Client, which is only used as an async context manager."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs

    async def __aenter__(self) -> _StubClient:
        return self

    async def __aexit__(self, *exc_info: object) -> None:
        return None


@pytest.fixture
def offline(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace the network and the file transfer, keeping every other step real."""
    seen: dict[str, Any] = {}

    async def fake_list(client: Any, ref: Any, password: str | None = None) -> list[RemoteFile]:
        seen["password"] = password
        return list(FILES)

    async def fake_download(
        client: Any, ref: Any, files: list[RemoteFile], directory: Path, **kwargs: Any
    ) -> list[FileResult]:
        seen["download_calls"] = seen.get("download_calls", 0) + 1
        seen["downloaded"] = [remote.name for remote in files]
        seen["kwargs"] = kwargs
        directory.mkdir(parents=True, exist_ok=True)
        results = []
        for remote in files:
            path = directory / remote.name
            path.write_bytes(b"x" * (remote.size_bytes or 0))
            results.append(
                FileResult(remote.name, "downloaded", size=path.stat().st_size, sha256="ab" * 32)
            )
        return results

    monkeypatch.setattr(cli, "Client", _StubClient)
    monkeypatch.setattr(cli, "list_files", fake_list)
    monkeypatch.setattr(cli, "download_all", fake_download)
    return seen


def test_a_plain_run_downloads_and_writes_the_report(
    offline: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report_path = tmp_path / "run.json"
    out = tmp_path / "out"

    code = main([SHARE, "-p", "demo", "-o", str(out), "--json-report", str(report_path)])

    assert code == EXIT_OK
    assert offline["password"] == "demo"
    assert offline["downloaded"] == ["a.gif", "b.gif"]
    assert (out / "a.gif").exists()

    report = Report.load(report_path)
    assert report.share == SHARE
    assert report.output == out
    assert [(entry.name, entry.status) for entry in report.files] == [
        ("a.gif", "downloaded"),
        ("b.gif", "downloaded"),
    ]
    assert "report:" in capsys.readouterr().out


def test_checksum_flag_reaches_the_downloader(offline: dict[str, Any], tmp_path: Path) -> None:
    main([SHARE, "-o", str(tmp_path / "out"), "--no-checksum"])
    assert offline["kwargs"]["checksum"] is False

    main([SHARE, "-o", str(tmp_path / "out2")])
    assert offline["kwargs"]["checksum"] is True


def test_list_json_is_machine_readable_and_marked_as_a_listing(
    offline: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([SHARE, "--list", "--json"]) == EXIT_OK
    payload = json.loads(capsys.readouterr().out.split("\n", 2)[2])
    assert payload["kind"] == "listing"
    assert payload["share"] == SHARE
    assert [entry["name"] for entry in payload["files"]] == ["a.gif", "b.gif"]
    assert "download_calls" not in offline


def test_a_listing_report_is_not_mistaken_for_a_run_report(
    offline: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    listing = tmp_path / "listing.json"
    assert main([SHARE, "--list", "--json-report", str(listing)]) == EXIT_OK
    assert json.loads(listing.read_text(encoding="utf-8"))["kind"] == "listing"

    assert main(["--verify-report", str(listing)]) == 1
    assert "is a --list listing" in capsys.readouterr().err


def test_dry_run_plans_without_downloading(
    offline: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    assert main([SHARE, "-o", str(out), "--dry-run"]) == EXIT_OK
    text = capsys.readouterr().out
    assert "[need] " in text
    assert "2 to fetch" in text
    assert "download_calls" not in offline
    assert not out.exists()


def test_retry_report_only_refetches_damaged_files(
    offline: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    report_path = tmp_path / "run.json"
    Report(
        share=SHARE,
        output=out,
        files=[
            FileResult("a.gif", "downloaded", size=1024, sha256="ab" * 32),
            FileResult("b.gif", "downloaded", size=2048, sha256="cd" * 32),
        ],
    ).save(report_path)

    # Nothing on disk and no recorded failure: verification is what finds the damage.
    assert cli.main(["--retry-report", str(report_path)]) == EXIT_OK
    assert offline["downloaded"] == ["a.gif", "b.gif"]

    merged = Report.load(report_path)
    assert [entry.name for entry in merged.files] == ["a.gif", "b.gif"]
    assert all(entry.status == "downloaded" for entry in merged.files)
    assert "damaged" in capsys.readouterr().out


def test_retry_report_reports_when_there_is_nothing_to_do(
    offline: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    out.mkdir()
    (out / "a.gif").write_bytes(b"x" * 1024)
    report_path = tmp_path / "run.json"
    Report(
        share=SHARE,
        output=out,
        files=[FileResult("a.gif", "downloaded", size=1024)],
    ).save(report_path)

    assert main(["--retry-report", str(report_path)]) == EXIT_OK
    assert "no retry needed" in capsys.readouterr().out
    assert "download_calls" not in offline
