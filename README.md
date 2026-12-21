# lanzou-dl

Download every file of a Lanzou Cloud (蓝奏云) share link in one run.

Folder shares on Lanzou are usually a flat pile of files that each have to be
opened and confirmed by hand, and the site sits behind an Aliyun anti-bot
JavaScript challenge that a plain HTTP client cannot pass. This tool lists the
share and fetches everything without a browser.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv tool install git+https://github.com/NingmengLemon/lanzou-dl
```

From a checkout, `uvx --from . lanzou-dl --help` runs it without installing
anything.

## Usage

```bash
lanzou-dl "https://example.invalid/b0demo123" -p demo
```

Files land in `downloads/<share id>/` unless `-o` says otherwise. The password
can also come from the link (`...?pwd=demo`); `--password` wins over it.

```
share: https://example.invalid/b0demo123
found: 3 file(s)
into : downloads/b0demo123
[ 1/3] ok   0.5s example.gif
...
2 downloaded (3.2 MiB), 1 already present, 0 failed
```

Exit code is `0` only when nothing failed, `1` when at least one file failed,
`2` for bad arguments. Failures are listed again on stderr.

Run `lanzou-dl --help` for every option.

## Documentation

- [docs/usage.md](docs/usage.md) covers the options, reports, re-runs and
  limits.
- [docs/development.md](docs/development.md) covers how it works, the layout,
  tests and releases.

## License

MIT. See [LICENSE](LICENSE).
