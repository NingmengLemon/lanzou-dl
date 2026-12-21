# Development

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
inline, and every file then goes through the `/fn` iframe and the signing
exchange described in `lanzou_dl.share`. The resulting URL expires quickly,
which is why `download_one` re-resolves it before every retry rather than
caching it.

**The node verification page.** Instead of redirecting to the CDN, the download
node can answer the `/file/` URL with a 200 HTML page that shows three
`验证并下载` buttons and a two-second loader. Only the middle button works; the
other two are decoys styled white-on-white by `.goto`, and their posts (`el=1`,
`el=3`) are answered `验证码错误`. `downloader._open_download` detects the page,
reads `file`, `sign` and the visible button's number, waits out the loader,
posts them to `ajax.php`, and continues at the URL the reply carries. A
`SignError` or refusal raises `DownloadError`, so the normal per-file retry
starts again with a fresh link. The live triggers and measurements are in
`docs/live-checks.md`.

The signing endpoint throttles bursts: a dozen signing requests in the same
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
wins. Pages have been seen naming an absolute signing host, and a relative
`/ajaxfiles.php` path; the caller resolves the endpoint against the page URL.

If Aliyun rotates the `acw_sc__v2` permutation or key, every request starts
coming back as the challenge script and `ChallengeFailed` names
`src/lanzou_dl/acw.py`, the one file to update.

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
  usage.md       user guide
  live-checks.md what can only be verified against the real site, and how
tests/
  fixtures/      captured page variants the parsers are tested against
```

## Setup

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

A few things cannot be unit tested, such as whether the download CDN still
honours `Range`, or which `/fn` variant a request returned.
[docs/live-checks.md](live-checks.md) records how each of those was established
and how to repeat it.

## Version and release

The version lives in `pyproject.toml`; `lanzou_dl.__version__` reads it back
from the installed metadata, and a test fails if the two ever disagree.

`uv build` produces a wheel and an sdist under `dist/`. Pushing a `v*` tag runs
`.github/workflows/release.yml`, which re-runs the tests, checks that the tag
agrees with the packaged version and that `CHANGELOG.md` has an entry for it,
smoke-tests both artifacts, uses that changelog section as the release notes,
and publishes them as a GitHub release. The workflow can also be run manually
with publishing off, so the pipeline can be rehearsed without cutting a release.
