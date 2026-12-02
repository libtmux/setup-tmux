# Changelog

Notable changes to `setup-tmux`.

## Unreleased

### action

- Add composite `action.yml` with SHA-pinned `actions/cache/restore` and
  `actions/cache/save` (`v6.1.0`), step-`env` input passing, process-local
  `github-token` handling, and immediate cache saving after validated installs.
- Expose `version`, `binary`, `prefix`, `mode`, `source`, `cache-key`, and
  `cache-hit` outputs.

### releases

- Add `releases.json` pinning SHA-256 digests for `tmux` source tarballs
  (`3.0a` through `3.8`), `tmux/tmux-builds` prebuilt binaries (`3.6a` through
  `3.8`, excluding `3.7`) across Linux and macOS (`amd64` and `arm64`), and
  `libevent 2.1.12`.

### engine

- Add Python 3.10+ stdlib engine (`scripts/setup_tmux.py`) with `plan`,
  `validate`, `install-deps`, and `install` subcommands.
- Support `version` and `version-file` (`.tmux-version`, `.tool-versions`,
  `mise.toml`), stable `latest` resolution, rolling `preview`, `3.9`+ GitHub
  Releases API lookup with mandatory HTTPS and 64-hex SHA-256 checks, and git
  `ref:`/`branch:`/`tag:`/`rev:` builds.
- Add two-tier immutable cache keys, `build.json` + SHA-256 + isolated daemon
  smoke validation, on-demand static `libevent 2.1.12`, ordered local patches,
  macOS `utf8proc`/`jemalloc` `./configure` handling, and retry/mirror-rotating
  `apt-get` installation.

### ci

- Add offline pytest unit suite and GitHub Actions workflow testing linting,
  prebuilt and source caching, rolling preview, custom compile flags and
  patches, git commits, `.tmux-version`, multi-version installs, and
  coexistence with `jdx/mise-action` on Linux and macOS.
