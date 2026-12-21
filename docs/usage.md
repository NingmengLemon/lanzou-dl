# Usage

```bash
lanzou-dl <share link> [options]
```

## Options

| Option | Meaning |
| --- | --- |
| `-p, --password` | share password |
| `-o, --output` | output directory |
| `-j, --jobs` | parallel downloads, default 4 |
| `--retries` | attempts per file, default 4; the link is re-resolved each attempt |
| `--resolve-interval` | minimum spacing between link requests, default 0.35s |
| `--overwrite` | re-download files that already exist |
| `--no-checksum` | skip hashing each file |
| `--list` | list the files and stop |
| `--list --json` | print that listing as JSON |
| `--dry-run` | show which files would be fetched, and which already exist |
| `--json-report PATH` | write the per-file result as JSON |
| `--retry-report PATH` | re-fetch what a report shows as failed or damaged |
| `--verify-report PATH` | re-check that the files a report recorded are intact |
| `--proxy URL` | route through a proxy |
| `--version` | print the version and exit |

Combinations that would do nothing useful are refused rather than ignored, for
example `--json` without `--list`, or `--verify-report` alongside
`--json-report`.

Exit code is `0` only when nothing failed, `1` when at least one file failed,
`2` for bad arguments. Failures are always listed again on stderr, so a run
never ends quietly with missing files.

## Reports, retries and verification

Lanzou publishes no checksum of its own, so a hash can only be compared against
an earlier report of the same download. That still catches a file that was
truncated after the fact, or one that something else overwrote.

```bash
# download and record what happened
lanzou-dl "$SHARE" -p "$PWD" -o out --json-report out/run.json

# did anything change on disk since?
lanzou-dl --verify-report out/run.json
#       ok  demo1.zip
#     SIZE  demo2.zip  expected 1000000, got 100000
# 1 of 2 file(s) intact

# fetch just the damaged or failed ones; the report is updated in place
lanzou-dl --retry-report out/run.json -p "$PWD"
lanzou-dl --verify-report out/run.json
```

`--retry-report` needs no share link, because the report records it. What it
re-fetches is the union of the entries that failed during the original run and
the entries that verification now finds missing, truncated or altered, so the
two commands above chain together.

A retry overlays its results onto the report it read instead of replacing it, so
the files that were already fine stay recorded and `--verify-report` keeps
covering them. The run report carries `"type": "run"` and `--list --json-report`
writes `"type": "listing"`, so a listing cannot be fed to `--verify-report` by
mistake.

Every report entry records its `status`, `size`, `attempts`, `sha256` and
`error`. A file that only succeeded on a later attempt shows
`(after N attempts)` on the progress line, so a run that silently retried does
not just look slow.

## Behaviour on re-runs

A file is skipped when its size is within the rounding bound of the size the
share reports, and a truncated `.part` file is resumed with a `Range` request.
`--overwrite` forces a fresh download.

Lanzou prints sizes with one decimal place (`1.5 M`, `310.4 K`), so the real
size can sit up to one unit of the last digit away from the printed one. That
bound, not a chosen percentage, is what the skip check uses; it cannot be
tightened without an extra round trip. Only a finished download is ever given
its final name, so an existing file is either complete or was placed there by
something else.

## Limits

- Download URLs are time-limited and single-purpose; they are not reusable
  across runs.
- Only shares reachable without an account are handled. Files behind an
  interactive captcha that needs user input are out of scope.
- A bare single-file link (`/iXXXXXXX`) works with the file's own 提取码, which
  is what its password prompt asks for. A file that also lives inside a
  password-protected folder is the exception: Lanzou answers 密码错误 for the
  folder password on the bare link, so the tool says so and points at the
  folder link.
- Promoted rows in a folder listing (`t != 0`) point outside the share and are
  skipped, which is what the site's own page does with them.
- Subfolders inside a share are a paid Lanzou feature. On an account without it
  the listing reports only plain files, so a share that contains a subfolder may
  come through incomplete.
- The tool reads the parameters each page publishes rather than hard-coding an
  API version, so a layout change raises `PageFormatError` instead of
  downloading the wrong thing. If Aliyun rotates its challenge constants,
  `ChallengeFailed` names `src/lanzou_dl/acw.py`, which is the one file to
  update.
- A download node that distrusts the client (the client's `Accept-Language`
  not starting with `zh-CN`, for instance) serves a page saying
  `系统发现您的网络异常，需要验证后下载文件` with three `验证并下载` buttons
  instead of redirecting to the CDN. `lanzou-dl` answers that page itself:
  it waits out the page's two-second loader, submits the working button's
  parameters, and follows the new link. No action is needed.
