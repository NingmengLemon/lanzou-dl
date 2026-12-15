"""Command line interface: ``lanzou-dl <share-link> [options]``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from pathlib import Path

from . import __version__
from .client import DEFAULT_RESOLVE_INTERVAL, Client, LanzouError
from .downloader import FileResult, download_all, plan_paths
from .report import Report, ReportError, VerifyResult, verify
from .share import RemoteFile, ShareRef, list_files, parse_share_url

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_STATUS_LABEL = {"downloaded": "ok", "skipped": "--", "failed": "!!"}

_VERIFY_LABEL = {
    "ok": "ok",
    "missing": "MISSING",
    "size": "SIZE",
    "hash": "HASH",
    "unrecorded": "NO-HASH",
}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lanzou-dl",
        description=(
            "Download every file of a Lanzou Cloud (蓝奏云) share link. "
            "Folder shares (/bXXXX, /s/XXXX) are listed and fetched in one run; "
            "the Aliyun acw_sc__v2 challenge is answered automatically."
        ),
    )
    parser.add_argument(
        "share",
        nargs="?",
        help="share link, e.g. https://example.invalid/b0demo123",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "-p", "--password", help="share password (also read from ?pwd= in the link)"
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        help="output directory (default: downloads/<share id>)",
    )
    parser.add_argument("-j", "--jobs", type=int, default=4, help="parallel downloads (default: 4)")
    parser.add_argument(
        "--retries", type=int, default=4, help="attempts per file, link re-resolved each time"
    )
    parser.add_argument(
        "--resolve-interval",
        type=float,
        default=DEFAULT_RESOLVE_INTERVAL,
        metavar="SECONDS",
        help=(
            "minimum spacing between download-link requests, which Lanzou throttles "
            f"(default: {DEFAULT_RESOLVE_INTERVAL})"
        ),
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="re-download files that already exist"
    )
    parser.add_argument(
        "--no-checksum",
        dest="checksum",
        action="store_false",
        help="skip hashing each file (faster, but reports carry no hash to verify against)",
    )
    parser.add_argument("--proxy", metavar="URL", help="proxy URL, e.g. http://127.0.0.1:7890")

    what = parser.add_argument_group("what to do")
    what.add_argument("--list", action="store_true", help="list the files and stop")
    what.add_argument(
        "--json",
        action="store_true",
        help="with --list, print the listing as JSON on stdout",
    )
    what.add_argument(
        "--dry-run",
        action="store_true",
        help="show what would be fetched, including which files already exist, and stop",
    )

    reports = parser.add_argument_group("reports")
    reports.add_argument(
        "--json-report", type=Path, metavar="PATH", help="write the per-file result as JSON"
    )
    reports.add_argument(
        "--retry-report",
        type=Path,
        metavar="PATH",
        help="re-run only the files that this report marked as failed",
    )
    reports.add_argument(
        "--verify-report",
        type=Path,
        metavar="PATH",
        help="re-check that the files a report recorded are still intact, then stop",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Never let an unencodable filename abort a run that is otherwise fine.
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)

    problem = _check_args(args, parser)
    if problem:
        print(f"error: {problem}", file=sys.stderr)
        return EXIT_USAGE

    try:
        return asyncio.run(_dispatch(args))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_FAILED
    except (LanzouError, ReportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED


def _check_args(args: argparse.Namespace, parser: argparse.ArgumentParser) -> str | None:
    """Reject combinations that would otherwise be ignored without a word."""
    if args.verify_report:
        if args.share:
            return "--verify-report re-checks a report on its own; drop the share link"
        ignored = [
            flag
            for flag, given in (
                ("--retry-report", args.retry_report),
                ("--json-report", args.json_report),
                ("--list", args.list),
                ("--dry-run", args.dry_run),
            )
            if given
        ]
        if ignored:
            return f"--verify-report only reads a report; {', '.join(ignored)} does nothing here"
        return None

    if args.json and not args.list:
        return "--json only formats the --list output; add --list"

    if args.retry_report:
        if args.share:
            return "--retry-report already names the share; drop the share link"
        if args.list or args.dry_run:
            return "--retry-report already knows which files to fetch; drop --list/--dry-run"
        return None

    if not args.share:
        parser.print_usage(sys.stderr)
        return "a share link is required, or use --retry-report / --verify-report"
    return None


async def _dispatch(args: argparse.Namespace) -> int:
    if args.verify_report:
        return _verify(args.verify_report, args.output)

    if args.retry_report:
        previous = Report.load(args.retry_report)
        destination = args.output or previous.output
        names = previous.needs_refetch(destination)
        if not names:
            print(f"{args.retry_report}: nothing failed and nothing is damaged, no retry needed")
            return EXIT_OK
        print(
            f"re-fetching {len(names)} file(s) that {args.retry_report} lists as failed or damaged"
        )
        return await _run_share(
            previous.share,
            args,
            destination,
            only=names,
            merge=previous,
            # Default to updating the report that was read, so a successful retry
            # stops being reported as a failure to --verify-report.
            report_path=args.json_report or args.retry_report,
        )

    return await _run_share(args.share, args, args.output, report_path=args.json_report)


async def _run_share(
    share: str,
    args: argparse.Namespace,
    output: Path | None,
    *,
    only: set[str] | None = None,
    merge: Report | None = None,
    report_path: Path | None = None,
) -> int:
    try:
        ref = parse_share_url(share)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    password = args.password or ref.password_from_url
    destination = output or Path("downloads") / ref.share_id.replace("/", "_")

    async with Client(proxy=args.proxy, resolve_interval=args.resolve_interval) as client:
        print(f"share: {ref.url}")
        files = await list_files(client, ref, password)
        print(f"found: {len(files)} file(s)")
        if not files:
            print("nothing to do")
            return EXIT_OK

        if only is not None:
            missing = sorted(only - {remote.name for remote in files})
            for name in missing:
                print(f"warning: {name} is not in the share any more, skipping", file=sys.stderr)
            files = [remote for remote in files if remote.name in only]
            print(f"selected: {len(files)} file(s)")
            if not files:
                return EXIT_FAILED

        if args.list:
            _print_listing(ref, files, as_json=args.json)
            if args.json_report:
                _write_listing(args.json_report, ref, files)
            return EXIT_OK

        if args.dry_run:
            _print_plan(files, destination)
            return EXIT_OK

        results = await download_all(
            client,
            ref,
            files,
            destination,
            jobs=args.jobs,
            retries=args.retries,
            overwrite=args.overwrite,
            password=password,
            checksum=args.checksum,
            on_done=_progress(len(files), destination),
        )

    if report_path:
        entries = merge.merged_files(results) if merge is not None else results
        Report(share=ref.url, output=destination, files=entries).save(report_path)

    return _summarise(results, destination, report_path)


def _verify(report_path: Path, directory: Path | None) -> int:
    report = Report.load(report_path)
    results = verify(report, directory)
    if not results:
        print(f"{report_path}: no downloaded files recorded, nothing to verify")
        return EXIT_OK

    width = max(len(result.name) for result in results)
    bad = 0
    for result in results:
        label = _VERIFY_LABEL.get(result.status, result.status)
        line = f"{label:>8}  {result.name:<{width}}"
        if result.status != "ok":
            line += f"  {result.detail}"
            bad += 1
        print(line)

    print(f"\n{len(results) - bad} of {len(results)} file(s) intact")
    if bad:
        print(
            f"re-fetch the damaged ones with: lanzou-dl --retry-report {report_path}",
            file=sys.stderr,
        )
        return EXIT_FAILED
    return EXIT_OK


def _listing_payload(ref: ShareRef, files: list[RemoteFile]) -> dict[str, object]:
    return {
        "type": "listing",
        "share": ref.url,
        "count": len(files),
        "files": [
            {"name": remote.name, "size": remote.size_text, "size_bytes": remote.size_bytes}
            for remote in files
        ],
    }


def _print_listing(ref: ShareRef, files: list[RemoteFile], *, as_json: bool = False) -> None:
    if as_json:
        print(json.dumps(_listing_payload(ref, files), ensure_ascii=False, indent=2))
        return
    width = max((len(remote.size_text) for remote in files), default=0)
    for index, remote in enumerate(files, start=1):
        print(f"{index:>4}. {remote.size_text:>{width}}  {remote.name}")


def _write_listing(path: Path, ref: ShareRef, files: list[RemoteFile]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(_listing_payload(ref, files), handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _print_plan(files: list[RemoteFile], destination: Path) -> None:
    paths = plan_paths(files, destination)
    have, total = 0, 0
    for remote, path in zip(files, paths, strict=True):
        exists = path.is_file()
        have += exists
        if not exists:
            total += remote.size_bytes or 0
        print(f"{'[have]' if exists else '[need]'} {path}")
    print(f"\n{len(files)} file(s), {len(files) - have} to fetch, about {_human(total)}")
    print(f"into: {destination}")


def _progress(total: int, output: Path):
    counter = {"done": 0}

    def report(result: FileResult) -> None:
        counter["done"] += 1
        label = _STATUS_LABEL.get(result.status, "??")
        detail = f"{result.seconds:5.1f}s" if result.status != "skipped" else "  --  "
        line = f"[{counter['done']:>{len(str(total))}}/{total}] {label} {detail} {result.name}"
        if result.attempts > 1:
            # A retry that worked still explains why the run took a while.
            line += f"  (after {result.attempts} attempts)"
        if result.status == "failed":
            line += f"\n         {result.error}"
        print(line, flush=True)

    print(f"into : {output}")
    return report


def _summarise(results: list[FileResult], output: Path, report_path: Path | None) -> int:
    counts = {"downloaded": 0, "skipped": 0, "failed": 0}
    total_bytes = 0
    for result in results:
        counts[result.status] = counts.get(result.status, 0) + 1
        if result.status == "downloaded":
            total_bytes += result.size

    print(
        f"\n{counts['downloaded']} downloaded ({_human(total_bytes)}), "
        f"{counts['skipped']} already present, {counts['failed']} failed"
    )
    print(f"into: {output}")
    if report_path:
        print(f"report: {report_path}")

    if counts["failed"]:
        print("\nfailed:", file=sys.stderr)
        for result in results:
            if result.status == "failed":
                print(f"  {result.name}: {result.error}", file=sys.stderr)
        if report_path:
            print(
                f"\nretry just these: lanzou-dl --retry-report {report_path} -p <password>",
                file=sys.stderr,
            )
        return EXIT_FAILED
    return EXIT_OK


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


__all__ = ["VerifyResult", "build_parser", "main"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
