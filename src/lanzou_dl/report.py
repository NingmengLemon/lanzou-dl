"""The per-run JSON report, and verification of what it recorded.

Lanzou publishes no checksum of its own, so a hash can only be compared against
an earlier report of the same download.  That is still worth having: it detects
a file that was truncated on disk after the fact, or one that an unrelated
process overwrote.  The report is also the failure list, since it records the
status and error of every file.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .downloader import FileResult, sha256_file

REPORT_VERSION = 2

#: Marks the schema of this file. ``--list --json-report`` writes the same flag
#: with ``type: "listing"``, so a run report has to say which one it is.
#: Version 1 called this field ``kind``; those files still load.
REPORT_TYPE = "run"

_VERIFIABLE = ("downloaded", "skipped")

#: Verification outcomes that mean the bytes on disk are not the bytes we got.
_NEEDS_REFETCH = frozenset({"missing", "size", "hash"})


class ReportError(ValueError):
    """A JSON file was not a report this tool can use."""


@dataclass
class VerifyResult:
    """What a re-check found for one entry of a report."""

    name: str
    status: str  # "ok" | "missing" | "size" | "hash" | "unrecorded"
    detail: str = ""


@dataclass
class Report:
    """The result of one download run."""

    share: str
    output: Path
    files: list[FileResult] = field(default_factory=list)
    generated: str = ""
    version: int = REPORT_VERSION

    @property
    def failed(self) -> list[FileResult]:
        return [entry for entry in self.files if entry.status == "failed"]

    def needs_refetch(self, directory: Path | None = None) -> set[str]:
        """Names to fetch again: the ones that failed, plus the ones now damaged.

        ``--verify-report`` points here, so a file that verification found
        truncated has to be part of this set, not only the entries that failed
        during the original run.
        """
        names = {entry.name for entry in self.failed}
        names.update(
            result.name for result in verify(self, directory) if result.status in _NEEDS_REFETCH
        )
        return names

    @property
    def downloaded(self) -> list[FileResult]:
        return [entry for entry in self.files if entry.status == "downloaded"]

    def merged_files(self, results: list[FileResult]) -> list[FileResult]:
        """Overlay *results* onto this report's entries, keeping the untouched ones.

        A retry run only covers the files that failed, so its results must not
        replace the whole report or the successful entries would be lost.
        """
        replacements = {result.name: result for result in results}
        merged = [replacements.get(entry.name, entry) for entry in self.files]
        known = {entry.name for entry in self.files}
        merged.extend(result for result in results if result.name not in known)
        return merged

    def to_json(self) -> dict[str, Any]:
        return {
            "type": REPORT_TYPE,
            "version": self.version,
            "share": self.share,
            "output": str(self.output),
            "generated": self.generated or datetime.now(UTC).isoformat(timespec="seconds"),
            "files": [
                {
                    "name": entry.name,
                    "status": entry.status,
                    "size": entry.size,
                    "seconds": round(entry.seconds, 3),
                    "attempts": entry.attempts,
                    "sha256": entry.sha256,
                    "error": entry.error,
                }
                for entry in self.files
            ],
        }

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("w", encoding="utf-8", newline="\n") as handle:
            json.dump(self.to_json(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    @classmethod
    def from_json(cls, payload: object, *, source: str = "") -> Report:
        where = f" in {source}" if source else ""
        if not isinstance(payload, dict):
            raise ReportError(f"a report must be a JSON object{where}")
        # The schema marker is checked before the version: a --list listing has
        # no `version` at all, and "this is a listing" is the useful thing to say.
        field = "type" if "type" in payload else "kind"
        found = payload.get(field)
        if found == "listing":
            raise ReportError(
                f"{source or 'that file'} is a --list listing, which has no per-file results"
            )
        if found != REPORT_TYPE:
            raise ReportError(f"expected a {REPORT_TYPE!r} report, got {field} {found!r}{where}")
        version = payload.get("version")
        if not isinstance(version, int) or not 1 <= version <= REPORT_VERSION:
            raise ReportError(
                f"report version {version!r}{where} is not one this tool can read "
                f"(it writes {REPORT_VERSION})"
            )
        share = payload.get("share")
        output = payload.get("output")
        entries = payload.get("files")
        if not isinstance(share, str) or not isinstance(output, str):
            raise ReportError(f"a report needs string `share` and `output` fields{where}")
        if not isinstance(entries, list):
            raise ReportError(f"a report needs a `files` list{where}")

        files: list[FileResult] = []
        for entry in entries:
            if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
                raise ReportError(f"every report entry needs a `name`{where}")
            status = entry.get("status")
            if not isinstance(status, str):
                raise ReportError(f"report entry {entry['name']!r} has no `status`{where}")
            digest = entry.get("sha256")
            files.append(
                FileResult(
                    name=entry["name"],
                    status=status,
                    size=int(entry.get("size") or 0),
                    seconds=float(entry.get("seconds") or 0.0),
                    error=entry.get("error"),
                    sha256=digest if isinstance(digest, str) else None,
                    attempts=int(entry.get("attempts") or 1),
                )
            )

        generated = payload.get("generated")
        return cls(
            share=share,
            output=Path(output),
            files=files,
            generated=generated if isinstance(generated, str) else "",
            version=REPORT_VERSION,
        )

    @classmethod
    def load(cls, path: Path) -> Report:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise ReportError(f"cannot read report {path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise ReportError(f"{path} is not valid JSON: {exc}") from exc
        return cls.from_json(payload, source=str(path))


def verify(report: Report, directory: Path | None = None) -> list[VerifyResult]:
    """Re-check every downloadable entry of *report* against the files on disk."""
    root = directory or report.output
    results: list[VerifyResult] = []
    for entry in report.files:
        if entry.status not in _VERIFIABLE:
            continue
        path = root / entry.name
        if not path.is_file():
            results.append(VerifyResult(entry.name, "missing", str(path)))
            continue
        actual = path.stat().st_size
        if entry.size and actual != entry.size:
            results.append(VerifyResult(entry.name, "size", f"expected {entry.size}, got {actual}"))
            continue
        if entry.sha256 is None:
            results.append(VerifyResult(entry.name, "unrecorded", "no hash in the report"))
            continue
        digest = sha256_file(path)
        if digest != entry.sha256:
            results.append(
                VerifyResult(
                    entry.name, "hash", f"expected {entry.sha256[:16]}..., got {digest[:16]}..."
                )
            )
            continue
        results.append(VerifyResult(entry.name, "ok"))
    return results
