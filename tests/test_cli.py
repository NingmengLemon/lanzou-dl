"""Tests for command line argument handling and the offline modes."""

from __future__ import annotations

from pathlib import Path

import pytest

from lanzou_dl.cli import EXIT_OK, EXIT_USAGE, main
from lanzou_dl.downloader import FileResult
from lanzou_dl.report import Report


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["--retry-report", "r.json", "https://example.invalid/b0demo123"],
        ["--verify-report", "r.json", "https://example.invalid/b0demo123"],
        # Combinations that would otherwise be ignored without a word.
        ["https://example.invalid/b0demo123", "--json"],
        ["https://example.invalid/b0demo123", "--retry-report", "r.json"],
        ["--retry-report", "r.json", "--list"],
        ["--verify-report", "r.json", "--json-report", "o.json"],
        ["--verify-report", "r.json", "--dry-run"],
    ],
)
def test_conflicting_or_missing_arguments_exit_as_usage_errors(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(argv) == EXIT_USAGE
    assert "error:" in capsys.readouterr().err


def test_verify_report_reports_intact_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from lanzou_dl.downloader import sha256_file

    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    report = Report(
        share="https://example.invalid/b0demo123",
        output=tmp_path,
        files=[FileResult("a.bin", "downloaded", size=3, sha256=sha256_file(target))],
    )
    path = tmp_path / "report.json"
    report.save(path)

    assert main(["--verify-report", str(path)]) == EXIT_OK
    assert "1 of 1 file(s) intact" in capsys.readouterr().out


def test_verify_report_fails_on_damage(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    report = Report(
        share="https://example.invalid/b0demo123",
        output=tmp_path,
        files=[FileResult("gone.bin", "downloaded", size=3, sha256="ab" * 32)],
    )
    path = tmp_path / "report.json"
    report.save(path)

    assert main(["--verify-report", str(path)]) == 1
    captured = capsys.readouterr()
    assert "MISSING" in captured.out
    assert "0 of 1 file(s) intact" in captured.out
    assert "--retry-report" in captured.err


def test_verify_report_uses_output_override(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The report records where it wrote, but -o can point somewhere else."""
    elsewhere = tmp_path / "moved"
    elsewhere.mkdir()
    (elsewhere / "a.bin").write_bytes(b"abc")
    report = Report(
        share="https://example.invalid/b0demo123",
        output=tmp_path / "vanished",
        files=[
            FileResult(
                "a.bin",
                "downloaded",
                size=3,
                sha256="ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad",
            )
        ],
    )
    path = tmp_path / "report.json"
    report.save(path)

    assert main(["--verify-report", str(path), "-o", str(elsewhere)]) == EXIT_OK
    assert "1 of 1 file(s) intact" in capsys.readouterr().out
