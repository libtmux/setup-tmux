# Changelog

Notable changes to `setup-tmux`.

## Unreleased

## 0.1.0 (2026-12-02)

Initial release of `libtmux/setup-tmux` for installing and caching `tmux` on
Linux and macOS GitHub Actions runners (`amd64` and `arm64`).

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
  `ref:`/`branch:`/`tag:`/`rev:` or bare branch/tag builds.
- Add two-tier immutable cache keys keyed on OS ABI (`ubuntu-24.04`,
  `ubuntu-26.04`, `macos-15`), `BUILD_RECIPE_VERSION`, bundled `libevent`
  digest, and optional custom-prefix `-p<sha8>` suffix, plus `build.json` +
  SHA-256 + isolated daemon smoke validation.
- Build on-demand static `libevent 2.1.12` (preserving archive `mtime`s on
  extraction), ordered local patches, and macOS `utf8proc`/`jemalloc`
  `./configure` handling.
- Probe installed compiler, headers, `ncurses`, `bison`, `pkg-config`, and
  autotools directly before invoking `apt-get` (with retry/mirror rotation and
  `NEEDRESTART_SUSPEND=1`) or Homebrew.

### ci

- Add offline pytest unit suite and GitHub Actions workflow testing linting,
  prebuilt and source caching, rolling preview, custom compile flags and
  patches, git commits, `.tmux-version`, multi-version installs, and
  coexistence with `jdx/mise-action` on Linux and macOS.
