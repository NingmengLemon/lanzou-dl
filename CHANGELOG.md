# Changelog

All notable changes are recorded here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project uses
[Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- The project is released under the MIT License.

### Fixed

- Downloads no longer fail when the download node answers the `/file/` URL with
  its HTML verification page (`系统发现您的网络异常，需要验证后下载文件`)
  instead of redirecting to the CDN. The page is read for its `file`, `sign`
  and the working button's number, its two-second loader is waited out, and
  `ajax.php` is posted before following the fresh URL. A refused answer is a
  normal `DownloadError`, so the existing retry re-resolves a new link.
- The node serves that page to clients whose `Accept-Language` does not start
  with `zh-CN` (measured with `zh-TW`, `en-US`, `ja-JP` and an empty value);
  the client's default header starts with `zh-CN`.

## [0.1.1] - 2026-12-21

### Fixed

- A `/fn` page that inlines a relative signing endpoint (`/ajaxfiles.php`) no
  longer crashes with a raw `ValueError: unknown url type` traceback: the
  endpoint is resolved against the page URL, and a URL that is still relative
  is refused with a readable message instead.

### Added

- Failed downloads record the exception type, so a failure whose exception has
  no message (`TimeoutError`, bare `OSError`) is no longer reported as an empty
  string.
- Report entries carry `attempts`, and the progress line shows
  `(after N attempts)`, which makes a transient retry visible instead of just
  making the run look slow.

### Changed

- The report's schema field is `type` rather than `kind`. Reports written by
  0.1.0 still load; the format version is now 2.
- Documentation is split into a concise README, a user guide and a developer
  guide under `docs/`.

## [0.1.0] - 2026-09-29

### Added

- Batch download of every file in a Lanzou Cloud folder share (`/bXXXX`,
  `/s/XXXX`) or single-file share (`/iXXXX`), with `-p` for the password and
  `-o` for the destination.
- A solver for Aliyun's `acw_sc__v2` JavaScript challenge, in pure Python, so
  the share pages and download hosts can be reached without a browser. The
  cookie is answered per host on first contact.
- Parallel downloads (`-j`) with per-file retries, `Range` resume from a
  `.part` file, and a byte-count check before a download is given its final
  name.
- Spacing of the link-signing requests (`--resolve-interval`), because
  `ajaxfile.php` answers a burst with `HTTP 409`.
- `--list` (`--json` for machine-readable output) and `--dry-run` to inspect a
  share without fetching it.
- `--json-report` records status, size, SHA-256 and error per file;
  `--verify-report` re-checks those files; `--retry-report` re-fetches whatever
  is failed or damaged and merges the outcome back into the report.
- Non-zero exit codes with the failure list repeated on stderr, so a run cannot
  end quietly with missing files.

[Unreleased]: https://github.com/NingmengLemon/lanzou-dl/compare/v0.1.1...HEAD
[0.1.1]: https://github.com/NingmengLemon/lanzou-dl/releases/tag/v0.1.1
[0.1.0]: https://github.com/NingmengLemon/lanzou-dl/releases/tag/v0.1.0
