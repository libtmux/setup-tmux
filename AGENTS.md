# AGENTS.md

Rules for `setup-tmux`, a self-contained composite GitHub Action that installs
and caches [tmux](https://github.com/tmux/tmux) on Linux and macOS (`amd64` and
`arm64`) with zero JavaScript bundle and zero third-party Python dependencies.

Follow the conventions already in the tree, and keep a change scoped to what
was asked for.

## What is here

| Path | What it is |
| --- | --- |
| `action.yml` | Composite GitHub Action wiring `plan`, cache restore, `validate`, `install-deps`, `install`, and cache save |
| `releases.json` | Canonical SHA-256 manifest for pinned tmux releases (`3.0a`–`3.8`), 4-platform prebuilts, and `libevent 2.1.12` |
| `scripts/setup_tmux.py` | Self-contained Python 3.10+ stdlib engine implementing `plan`, `validate`, `install-deps`, and `install` |
| `tests/test_setup_tmux.py` | Offline pytest suite covering planning, caching, validation, Darwin flags, and safe archive extraction |
| `.github/workflows/ci.yml` | Lint, unit tests, and Linux/macOS live CI matrix |
| `CHANGELOG.md` | Release ledger under `## Unreleased` |

## Which policy applies

- Documentation, prose, comments, error messages, `CHANGELOG.md`, and commit
  messages: [`libtmux/.github/WRITING.md`][org-writing]
- Reporting or assessing a vulnerability:
  [`libtmux/.github/SECURITY.md`][org-security]

## Action invariants

- **Zero `dist/` bundle, Python 3.10+ stdlib only.** Keep
  `scripts/setup_tmux.py` free of third-party packages and compatible with
  Python 3.10 (do not require Python 3.11+ modules like `tomllib` without a
  fallback, `datetime.UTC`, `hashlib.file_digest`, or `tarfile` `filter=`).
- **No `${{ inputs.* }}` inside `run:` blocks.** Pass every action input
  through step `env:` variables in `action.yml`.
- **Keep `github-token` process-local.** Never write `GITHUB_TOKEN`,
  `github-token`, or any `MISE_*` variable to `$GITHUB_ENV`, `plan.json`, or
  `build.json`.
- **Pin third-party actions to full commit SHAs.** Never float mutable tags in
  `action.yml` or `.github/workflows/`.
- **Verify every download with a 64-hex SHA-256 over HTTPS.** Reject HTTP URLs,
  HTTP redirects, remote patch URLs, symlinks, and path traversal in archives.
- **Skip OS deps and builds on valid cache hits.** Only run `install-deps` when
  `validate` returns `valid=false`, `mode == source`, and
  `install-dependencies == true`.
- **Two-tier immutable cache keys.** Keep prebuilt keys independent of runner
  OS version; key source builds on source digest, OS ABI (not volatile
  `ImageVersion`), architecture, configure arguments, ordered patch digests,
  `bundle-libevent` (and bundled `libevent` digest), and
  `BUILD_RECIPE_VERSION`. Append `-p<sha8>` when a custom `prefix` is set.

## Local checks

Run before committing:

```console
$ uvx ruff check --target-version py310 scripts/ tests/
$ uvx ruff format --check scripts/ tests/
$ uv run --with pytest pytest tests/test_setup_tmux.py
$ actionlint .github/workflows/ci.yml
```

## Change discipline

- Make the smallest coherent change that solves the verified problem; keep
  unrelated cleanup out of it.
- Reuse an existing file, helper, or test before adding a new one.
- A passing gate is evidence only once it has been shown capable of failing.
  Pair a new test with a deliberate break that proves it bites.

[org-writing]: https://github.com/libtmux/.github/blob/main/WRITING.md
[org-security]: https://github.com/libtmux/.github/blob/main/SECURITY.md
