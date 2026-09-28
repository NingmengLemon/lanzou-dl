"""Command line interface: ``lanzou-dl <share-link> [options]``."""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import sys
from pathlib import Path

from .client import DEFAULT_RESOLVE_INTERVAL, Client, LanzouError
from .downloader import FileResult, download_all
from .share import RemoteFile, ShareRef, list_files, parse_share_url

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_USAGE = 2

_STATUS_LABEL = {"downloaded": "ok", "skipped": "--", "failed": "!!"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lanzou-dl",
        description=(
            "Download every file of a Lanzou Cloud (蓝奏云) share link. "
            "Folder shares (/bXXXX, /s/XXXX) are listed and fetched in one run; "
            "the Aliyun acw_sc__v2 challenge is answered automatically."
        ),
    )
    parser.add_argument("share", help="share link, e.g. https://example.invalid/b0demo123")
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
    parser.add_argument("--list", action="store_true", help="only list the files, download nothing")
    parser.add_argument("--proxy", help="proxy URL, e.g. http://127.0.0.1:7890")
    parser.add_argument(
        "--json-report", type=Path, help="write the per-file result of this run as JSON"
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        # Never let an unencodable filename abort a run that is otherwise fine.
        with contextlib.suppress(AttributeError, ValueError):
            stream.reconfigure(errors="replace")

    args = build_parser().parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        return EXIT_FAILED
    except LanzouError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_FAILED


async def _run(args: argparse.Namespace) -> int:
    try:
        ref = parse_share_url(args.share)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE

    password = args.password or ref.password_from_url
    output = args.output or Path("downloads") / ref.share_id.replace("/", "_")

    async with Client(proxy=args.proxy, resolve_interval=args.resolve_interval) as client:
        print(f"share: {ref.url}")
        files = await list_files(client, ref, password)
        print(f"found: {len(files)} file(s)")
        if not files:
            print("nothing to do")
            return EXIT_OK

        if args.list:
            _print_listing(files)
            return EXIT_OK

        results = await download_all(
            client,
            ref,
            files,
            output,
            jobs=args.jobs,
            retries=args.retries,
            overwrite=args.overwrite,
            password=password,
            on_done=_progress(len(files), output),
        )

    if args.json_report:
        _write_report(args.json_report, ref, output, results)

    return _summarise(results, output)


def _print_listing(files: list[RemoteFile]) -> None:
    width = max((len(f.size_text) for f in files), default=0)
    for index, remote in enumerate(files, start=1):
        print(f"{index:>4}. {remote.size_text:>{width}}  {remote.name}")


def _progress(total: int, output: Path):
    counter = {"done": 0}

    def report(result: FileResult) -> None:
        counter["done"] += 1
        label = _STATUS_LABEL.get(result.status, "??")
        detail = f"{result.seconds:5.1f}s" if result.status != "skipped" else "  --  "
        line = f"[{counter['done']:>{len(str(total))}}/{total}] {label} {detail} {result.name}"
        if result.status == "failed":
            line += f"\n         {result.error}"
        print(line, flush=True)

    print(f"into : {output}")
    return report


def _write_report(path: Path, ref: ShareRef, output: Path, results: list[FileResult]) -> None:
    payload = {
        "share": ref.url,
        "output": str(output),
        "files": [
            {
                "name": result.name,
                "status": result.status,
                "size": result.size,
                "seconds": round(result.seconds, 3),
                "error": result.error,
            }
            for result in results
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(payload, handle, ensure_ascii=False, indent=2)
        handle.write("\n")


def _summarise(results: list[FileResult], output: Path) -> int:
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

    if counts["failed"]:
        print("\nfailed:", file=sys.stderr)
        for result in results:
            if result.status == "failed":
                print(f"  {result.name}: {result.error}", file=sys.stderr)
        return EXIT_FAILED
    return EXIT_OK


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if value < 1024 or unit == "GiB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    raise AssertionError("unreachable")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
