# setup-tmux

A self-contained composite GitHub Action to install and cache
[tmux](https://github.com/tmux/tmux) on Linux and macOS (`amd64` and `arm64`).

[![CI](https://github.com/libtmux/setup-tmux/actions/workflows/ci.yml/badge.svg)](https://github.com/libtmux/setup-tmux/actions/workflows/ci.yml)
[![license](https://img.shields.io/badge/license-MIT-red)](LICENSE)

Requires Python 3.10 or newer on the runner (preinstalled on GitHub-hosted
Ubuntu and macOS runners). Releases before 1.0 may adjust inputs or defaults;
see the [changelog](CHANGELOG.md).

## Quick start

Install the latest stable tmux release and add it to `PATH`:

```yaml
steps:
  - uses: actions/checkout@v7
  - uses: libtmux/setup-tmux@v0
  - run: tmux -V
```

Pin a specific release:

```yaml
- uses: libtmux/setup-tmux@v0
  with:
    version: "3.8"
```

Read the version from `.tmux-version`, `.tool-versions`, or `mise.toml`:

```yaml
- uses: libtmux/setup-tmux@v0
  with:
    version-file: .tmux-version
```

## Versions and install modes

- **Prebuilt releases (`mode: prebuilt`)**: `3.6a` through `3.8` (except `3.7`)
  and rolling `preview` download verified `tmux/tmux-builds` archives with no
  compiler or OS packages needed. `3.9` and newer query the GitHub Releases API
  and require HTTPS URLs with 64-hex SHA-256 digests.
- **Source releases (`mode: source`)**: `3.0a` through `3.5a`, `3.7`, or any
  release with `compile: true`, `configure-args`, `patches`, or
  `bundle-libevent: true` build from verified source tarballs with static
  `libevent 2.1.12` by default (`bundle-libevent: auto`).
- **Git refs (`mode: source`)**: Pass `rev:<sha>`, `tag:<tag>`,
  `branch:<name>`, `ref:<ref>`, or a 40-hex commit SHA (optionally with an
  alternate `repo`). Refs resolve to a 40-hex commit SHA during planning so
  branch caches never go stale.
- **`latest`**: Resolves to the newest stable release (never rolling `preview`).

## Custom builds and multi-version jobs

Build a patched release with custom `./configure` arguments:

```yaml
- uses: libtmux/setup-tmux@v0
  with:
    version: "3.8"
    compile: "true"
    configure-args: "--disable-utf8proc"
    patches: |
      ./patches/01-banner.patch
      ./patches/02-extra.patch
```

Install multiple versions in one job without modifying `PATH`:

```yaml
- id: tmux-37c
  uses: libtmux/setup-tmux@v0
  with:
    version: "3.7c"
    add-to-path: "false"

- id: tmux-38
  uses: libtmux/setup-tmux@v0
  with:
    version: "3.8"
    add-to-path: "false"

- run: |
    "${{ steps.tmux-37c.outputs.binary }}" -V
    "${{ steps.tmux-38.outputs.binary }}" -V
```

## Caching

Validated installations are cached immediately after install via
`actions/cache` so failed downstream test steps retain the binary:

- **Prebuilt key**:
  `tmux-prebuilt-v1-<os>-<arch>-<version>-<archive-sha256[:16]>` (independent
  of runner OS version).
- **Source key**:
  `tmux-source-v1-<os>-<arch>-<os-abi>-<ref-slug>-<hash16(...)>` incorporating
  source digest, OS ABI (`ubuntu-24.04`, `ubuntu-26.04`, `macos-15`,
  independent of weekly `ImageVersion` patch rollouts), architecture,
  `configure-args`, ordered patch digests, `bundle-libevent` (+ bundled
  `libevent` digest), and `BUILD_RECIPE_VERSION`.
- When a custom `prefix` is supplied, `-p<sha8>` is appended so
  `actions/cache` never restores an archive recorded for a different path.

Restored caches are verified against `build.json`, binary SHA-256, `tmux -V`,
and an isolated daemon smoke probe. Valid hits skip OS dependency installation
and compilation completely.

## Inputs

| Input | Default | Description |
| --- | --- | --- |
| `version` | `""` (`latest`) | Release (`3.8`, `3.5a`), `latest`, `preview`, or git ref (`rev:`, `tag:`, `branch:`, `ref:`) |
| `version-file` | `""` | Path to `.tmux-version`, `.tool-versions`, or `mise.toml` |
| `prefix` | `""` | Custom install prefix (`<prefix>/bin/tmux`); defaults to a key-scoped directory under `RUNNER_TEMP` |
| `add-to-path` | `"true"` | Prepend `<prefix>/bin` to `GITHUB_PATH` |
| `compile` | `"false"` | Force a source build even when a prebuilt exists |
| `configure-args` | `""` | Extra `./configure` arguments (install-dir flags refused); forces source build |
| `patches` | `""` | Newline-separated ordered local patch files; forces source build |
| `repo` | `https://github.com/tmux/tmux.git` | Git repository URL for git builds |
| `bundle-libevent` | `"auto"` | `auto` (static `libevent 2.1.12` on source builds), `true` (force source + static), or `false` (system `libevent`) |
| `cache` | `"true"` | Restore and save validated installs with `actions/cache` |
| `install-dependencies` | `"true"` | Install missing `apt-get`/`brew` build dependencies on source cache misses |
| `skip-smoke-test` | `"false"` | Skip the isolated tmux daemon probe after `tmux -V` |
| `github-token` | `${{ github.token }}` | Process-local token for GitHub Releases API lookups (never written to `GITHUB_ENV`) |

## Outputs

| Output | Description |
| --- | --- |
| `version` | Version reported by `tmux -V` (without the `tmux ` prefix) |
| `binary` | Absolute path to `<prefix>/bin/tmux` |
| `prefix` | Absolute path to the install prefix directory |
| `mode` | Install mode: `prebuilt` or `source` |
| `source` | Archive SHA-256 for releases/previews, or 40-hex commit SHA for git builds |
| `cache-key` | Immutable cache key for the installation |
| `cache-hit` | `"true"` when a validated cached installation was restored, else `"false"` |

## Platform support and license

- Linux (`amd64`, `arm64`)
- macOS (`amd64`, `arm64`)

Released under the [MIT License](LICENSE). Part of
[libtmux](https://libtmux.org/).
