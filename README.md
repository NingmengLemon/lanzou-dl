# lanzou-dl

Download every file of a Lanzou Cloud (蓝奏云) share link in one run.

Folder shares on Lanzou are usually a flat pile of files that each have to be
opened and confirmed by hand, and the site sits behind an Aliyun anti-bot
JavaScript challenge that a plain HTTP client cannot pass. This tool lists the
share and fetches everything without a browser.

## Requirements

- Python 3.11+
- [uv](https://docs.astral.sh/uv/) (or plain `pip install .`)

## Install

Run it straight from a checkout, installing nothing:

```bash
uvx --from . lanzou-dl --help
```

Or put the command on your `PATH`, from a checkout or straight from GitHub:

```bash
uv tool install .
uv tool install git+https://github.com/NingmengLemon/lanzou-dl
uv tool upgrade lanzou-dl   # after pulling new changes
```

`uv build` produces a wheel and an sdist under `dist/`. Pushing a `v*` tag runs
`.github/workflows/release.yml`, which re-runs the tests, checks that
`CHANGELOG.md` mentions the version, smoke-tests both artifacts, and publishes
them as a GitHub release.

## Usage

```bash
uv run lanzou-dl "https://example.invalid/b0demo123" -p demo
```

Files land in `downloads/<share id>/` unless `-o` says otherwise.

```
share: https://example.invalid/b0demo123
found: 3 file(s)
into : downloads/b0demo123
[ 1/3] ok   0.5s example.gif
...
2 downloaded (3.2 MiB), 1 already present, 0 failed
into: downloads/b0demo123
```

The password can also be part of the link (`...?pwd=demo`); `--password` wins
over it.

### Options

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
uv run lanzou-dl "$SHARE" -p "$PWD" -o out --json-report out/run.json

# did anything change on disk since?
uv run lanzou-dl --verify-report out/run.json
#       ok  demo1.zip
#     SIZE  demo2.zip  expected 1000000, got 100000
# 1 of 2 file(s) intact

# fetch just the damaged or failed ones; the report is updated in place
uv run lanzou-dl --retry-report out/run.json -p "$PWD"
uv run lanzou-dl --verify-report out/run.json
```

`--retry-report` needs no share link, because the report records it. What it
re-fetches is the union of the entries that failed during the original run and
the entries that verification now finds missing, truncated or altered, so the
two commands above chain together.

A retry overlays its results onto the report it read instead of replacing it, so
the files that were already fine stay recorded and `--verify-report` keeps
covering them. The run report carries `"kind": "run"` and `--list --json-report`
writes `"kind": "listing"`, so a listing cannot be fed to `--verify-report` by
mistake.

## Behaviour on re-runs

A file is skipped when its size is within the rounding bound of the size the
share reports (see below), and a truncated `.part` file is resumed with a
`Range` request. `--overwrite` forces a fresh download.

Lanzou prints sizes with one decimal place (`1.5 M`, `310.4 K`), so the real
size can sit up to one unit of the last digit away from the printed one. That
bound, not a chosen percentage, is what `lanzou_dl.share.size_slack` returns and
what the skip check uses; it cannot be tightened without an extra round trip.
Only a finished download is ever given its final name, so an existing file is
either complete or was placed there by something else.

## How it works

Two things stand between a plain HTTP client and the files.

**The Aliyun `acw_sc__v2` challenge.** The first request from an unknown client
is answered with a small obfuscated script instead of the page. The script
reorders a per-response hex string through a fixed permutation table and XORs
the result with a fixed key to build an `acw_sc__v2` cookie, then reloads.
`lanzou_dl.acw` reproduces both steps in about 40 lines of Python, so no
JavaScript engine or headless browser is needed, and `lanzou_dl.client` solves
the challenge transparently the first time each host presents it.

**The download handshake.** A folder share publishes its own request parameters
inline, and every file then goes through the `/fn` iframe and `ajaxfile.php`
exchange described in `lanzou_dl.share`. The resulting URL expires quickly,
which is why `download_one` re-resolves it before every retry rather than
caching it.

`ajaxfile.php` also throttles bursts: a dozen signing requests in the same
second come back as `HTTP 409` with a body of `<body> 403 </body>`. Signing is
therefore spaced by `Client.resolve_gate` independently of `-j`, so raising the
download concurrency does not raise the signing rate. Retries back off with
jitter on top of that.

The inline-JavaScript readers in `jsparse.py` are deliberately not a JavaScript
parser. They read the page's own `$.ajax` call and its `var` declarations, and
one detail of real scoping matters: Lanzou writes both
`var x = ''; var x = 'real';` (later assignment wins) and
`var kdns = 1; if (...) { var kdns = 0; }` (the nested one is conditional and
cannot be evaluated here), so the shallowest assignment at the last position
wins.

## Limits

- Download URLs are time-limited and single-purpose; they are not reusable
  across runs.
- Only shares reachable without an account are handled. Files behind a real
  interactive captcha are out of scope.
- A bare single-file link (`/iXXXXXXX`) works with the file's own 提取码, which
  is what its password prompt asks for. A file that also lives inside a
  password-protected folder is the exception: Lanzou answers 密码错误 for the
  folder password on the bare link (checked against both `ajaxfile.php` and the
  older `ajaxm.php`, with and without the newer `websign` fields), so the tool
  says so and points at the folder link. Those two pages have byte-identical
  request shapes, so the difference is on Lanzou's side, not a parsing choice.
- Promoted rows in a folder listing (`t != 0`) point outside the share and are
  skipped, which is what the site's own page does with them.
- Subfolders inside a share are a paid Lanzou feature. Without an account that
  has it, there was no way to observe how they are represented: every listing
  read returned plain files (`t = 0`) or a promoted row (`t = 1`) and nothing
  else, so a share that does contain a subfolder may come through incomplete.
- The tool reads the parameters each page publishes rather than hard-coding an
  API version, so a layout change raises `PageFormatError` instead of
  downloading the wrong thing. The `acw_sc__v2` permutation and key are fixed
  constants of that challenge; if Aliyun rotates them, `ChallengeFailed` names
  `src/lanzou_dl/acw.py`, which is the one file to update.

## Layout

```
src/lanzou_dl/
  acw.py         Aliyun acw_sc__v2 challenge solver
  client.py      httpx wrapper that answers the challenge, plus the sign throttle
  jsparse.py     readers for the inline JavaScript that drives the XHRs
  share.py       share parsing, folder listing, download-URL handshake
  downloader.py  parallel downloads, resume, size and hash verification
  report.py      the run report, retries and re-verification
  cli.py         command line interface
docs/
  live-checks.md what can only be verified against the real site, and how
tests/
  fixtures/      captured page variants the parsers are tested against
```

## Development

```bash
uv sync --all-groups
uv run pytest
uv run ruff check .
uv run ruff format --check .
```

`.github/workflows/ci.yml` runs exactly those steps on Linux and Windows against
Python 3.11 and 3.13. The unit tests never touch the network; the workflow also
carries a manual `workflow_dispatch` job that lists one share through the real
site when you want that.

The version lives in `pyproject.toml`; `lanzou_dl.__version__` reads it back from
the installed metadata, and a test fails if the two ever disagree.

A few things cannot be unit tested, such as whether the download CDN still
honours `Range`, or which `/fn` variant a request returned. [docs/live-checks.md](docs/live-checks.md)
records how each of those was established and how to repeat it.
