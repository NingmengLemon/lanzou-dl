"""Tests for the run report and its verification."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lanzou_dl.downloader import FileResult, sha256_file
from lanzou_dl.report import REPORT_VERSION, Report, ReportError, verify

# Known-answer vector from FIPS 180-2 appendix B.
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_sha256_file_matches_a_known_vector(tmp_path: Path) -> None:
    target = tmp_path / "abc.bin"
    target.write_bytes(b"abc")
    assert sha256_file(target) == ABC_SHA256


def test_sha256_file_streams_a_file_larger_than_its_chunk(tmp_path: Path) -> None:
    import hashlib

    payload = bytes(range(256)) * 5000  # 1.28 MB, so several 1 MB chunks
    target = tmp_path / "big.bin"
    target.write_bytes(payload)
    assert sha256_file(target) == hashlib.sha256(payload).hexdigest()


def _report(tmp_path: Path, files: list[FileResult]) -> Report:
    return Report(share="https://example.invalid/b0test", output=tmp_path, files=files)


def test_report_round_trips_through_json(tmp_path: Path) -> None:
    original = _report(
        tmp_path,
        [
            FileResult("a.gif", "downloaded", size=12, seconds=1.5, sha256="ab" * 32),
            FileResult("b.gif", "failed", error="HTTP 409"),
            FileResult("c.gif", "skipped", size=34),
        ],
    )
    path = tmp_path / "report.json"
    original.save(path)
    loaded = Report.load(path)

    assert loaded.share == original.share
    assert loaded.output == tmp_path
    assert loaded.generated
    assert [entry.name for entry in loaded.files] == ["a.gif", "b.gif", "c.gif"]
    assert loaded.files[0].sha256 == "ab" * 32
    assert loaded.files[1].error == "HTTP 409"
    assert loaded.files[2].sha256 is None
    assert [entry.name for entry in loaded.failed] == ["b.gif"]


@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"share": "x", "output": "y"},
        {"version": 999, "share": "x", "output": "y", "files": []},
        {"version": REPORT_VERSION, "share": 1, "output": "y", "files": []},
        {"version": REPORT_VERSION, "share": "x", "output": "y", "files": [{"status": "ok"}]},
    ],
)
def test_report_rejects_payloads_it_cannot_use(tmp_path: Path, payload: object) -> None:
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    with pytest.raises(ReportError):
        Report.load(path)


def test_report_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(ReportError, match="not valid JSON"):
        Report.load(path)


def test_describe_error_never_returns_an_empty_string() -> None:
    """A report that says a file failed without saying how is useless."""
    from lanzou_dl.downloader import describe_error

    assert describe_error(TimeoutError()) == "TimeoutError"
    assert describe_error(OSError()) == "OSError"
    assert describe_error(ValueError("bad sign")) == "ValueError: bad sign"
    assert describe_error(None) == "unknown error"


def test_attempts_survive_the_report_round_trip(tmp_path: Path) -> None:
    original = _report(
        tmp_path,
        [FileResult("a.gif", "downloaded", size=12, attempts=3)],
    )
    path = tmp_path / "report.json"
    original.save(path)
    assert Report.load(path).files[0].attempts == 3
    # A report written before this field existed still reads back as one attempt.
    payload = json.loads(path.read_text(encoding="utf-8"))
    del payload["files"][0]["attempts"]
    assert Report.from_json(payload).files[0].attempts == 1


def test_a_version_1_report_still_loads(tmp_path: Path) -> None:
    """Version 1 named the schema field `kind`; those files must keep working."""
    payload = {
        "kind": "run",
        "version": 1,
        "share": "https://example.invalid/b0test",
        "output": str(tmp_path),
        "generated": "2026-01-01T00:00:00+00:00",
        "files": [
            {
                "name": "a.gif",
                "status": "downloaded",
                "size": 1,
                "seconds": 0.1,
                "sha256": "00" * 32,
                "error": None,
            }
        ],
    }
    path = tmp_path / "v1.json"
    path.write_text(json.dumps(payload), encoding="utf-8")

    loaded = Report.load(path)
    assert loaded.version == REPORT_VERSION
    assert loaded.files[0].name == "a.gif"
    assert loaded.files[0].attempts == 1


def test_the_schema_field_is_named_type(tmp_path: Path) -> None:
    path = tmp_path / "report.json"
    _report(tmp_path, [FileResult("a.gif", "downloaded", size=1)]).save(path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["type"] == "run"
    assert "kind" not in payload


def test_verify_accepts_intact_files(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"abc")
    report = _report(tmp_path, [FileResult("a.bin", "downloaded", size=3, sha256=ABC_SHA256)])

    results = verify(report)
    assert [(result.name, result.status) for result in results] == [("a.bin", "ok")]


def test_verify_detects_each_kind_of_damage(tmp_path: Path) -> None:
    (tmp_path / "good.bin").write_bytes(b"abc")
    (tmp_path / "short.bin").write_bytes(b"ab")
    (tmp_path / "wrong.bin").write_bytes(b"abd")
    report = _report(
        tmp_path,
        [
            FileResult("good.bin", "downloaded", size=3, sha256=ABC_SHA256),
            FileResult("short.bin", "downloaded", size=3, sha256=ABC_SHA256),
            FileResult("wrong.bin", "downloaded", size=3, sha256=ABC_SHA256),
            FileResult("gone.bin", "downloaded", size=3, sha256=ABC_SHA256),
            FileResult("nohash.bin", "skipped", size=3),
            # Failed entries have nothing to verify and must not be reported.
            FileResult("never.bin", "failed", error="boom"),
        ],
    )
    (tmp_path / "nohash.bin").write_bytes(b"abc")

    statuses = {result.name: result.status for result in verify(report)}
    assert statuses == {
        "good.bin": "ok",
        "short.bin": "size",
        "wrong.bin": "hash",
        "gone.bin": "missing",
        "nohash.bin": "unrecorded",
    }


def test_merged_files_overlays_results_without_losing_the_rest(tmp_path: Path) -> None:
    """A retry only covers the failures, so the other entries must survive."""
    previous = _report(
        tmp_path,
        [
            FileResult("a.gif", "downloaded", size=1, sha256="aa" * 32),
            FileResult("b.gif", "failed", error="HTTP 409"),
            FileResult("c.gif", "downloaded", size=3, sha256="cc" * 32),
        ],
    )
    retried = [
        FileResult("b.gif", "downloaded", size=2, sha256="bb" * 32),
        FileResult("new.gif", "downloaded", size=4, sha256="dd" * 32),
    ]

    merged = previous.merged_files(retried)
    assert [(entry.name, entry.status) for entry in merged] == [
        ("a.gif", "downloaded"),
        ("b.gif", "downloaded"),
        ("c.gif", "downloaded"),
        ("new.gif", "downloaded"),
    ]
    # The untouched entries keep their own hashes rather than being replaced.
    assert merged[0].sha256 == "aa" * 32
    assert merged[1].sha256 == "bb" * 32
    assert previous.merged_files([]) == previous.files


def test_verify_can_look_in_another_directory(tmp_path: Path) -> None:
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "a.bin").write_bytes(b"abc")
    report = _report(tmp_path, [FileResult("a.bin", "downloaded", size=3, sha256=ABC_SHA256)])

    assert [result.status for result in verify(report, elsewhere)] == ["ok"]
    assert [result.status for result in verify(report)] == ["missing"]
