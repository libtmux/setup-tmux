"""Offline unit tests for setup_tmux.py, releases.json, and action.yml."""

from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import pathlib
import stat
import sys
import tarfile
import urllib.request
from typing import Any

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent


def _load_setup_tmux() -> Any:
    spec = importlib.util.spec_from_file_location(
        "setup_tmux", REPO_ROOT / "scripts" / "setup_tmux.py"
    )
    assert spec is not None
    assert spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["setup_tmux"] = mod
    spec.loader.exec_module(mod)
    return mod


setup_tmux = _load_setup_tmux()


def _make_tar_gz(
    path: pathlib.Path,
    entries: list[tuple[str, bytes | None, int, str]],
) -> pathlib.Path:
    """Create a .tar.gz with arbitrary file/dir/symlink/hardlink members."""
    with tarfile.open(path, mode="w:gz") as tf:
        for name, data, mode, kind in entries:
            info = tarfile.TarInfo(name=name)
            info.mode = mode
            if kind == "file":
                assert data is not None
                info.type = tarfile.REGTYPE
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            elif kind == "dir":
                info.type = tarfile.DIRTYPE
                tf.addfile(info)
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = data.decode() if data else "target"
                tf.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = data.decode() if data else "target"
                tf.addfile(info)
            else:
                raise ValueError(f"unknown kind: {kind}")
    return path


def _make_fake_tmux(binary: pathlib.Path, version_str: str = "3.8") -> None:
    """Create a tiny POSIX executable mimicking `tmux -V` and smoke probe."""
    binary.parent.mkdir(parents=True, exist_ok=True)
    binary.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = "-V" ]; then\n'
        f'  printf "tmux %s\\n" "{version_str}"\n'
        "  exit 0\n"
        "fi\n"
        'sock=""\n'
        "while [ $# -gt 0 ]; do\n"
        '  if [ "$1" = "-S" ]; then\n'
        '    sock="$2"\n'
        "    shift 2\n"
        "    continue\n"
        "  fi\n"
        '  case "$1" in\n'
        '    new-session) [ -n "$sock" ] && : > "$sock"; exit 0 ;;\n'
        f'    display-message) printf "%s\\n" "{version_str}"; exit 0 ;;\n'
        '    kill-server) [ -n "$sock" ] && rm -f "$sock"; exit 0 ;;\n'
        "  esac\n"
        "  shift\n"
        "done\n"
        "exit 0\n",
        encoding="utf-8",
    )
    os.chmod(
        binary,
        stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
    )


def _no_net(url: str, allow_missing: bool = False) -> Any:
    raise AssertionError(
        f"unexpected network fetch: {url} (allow_missing={allow_missing})"
    )


def _no_git(repo: str, ref: str, kind: str | None) -> str:
    raise AssertionError(f"unexpected git ls-remote: {repo} {ref} ({kind})")


# ---------------------------------------------------------------------------
# Manifest & platform tests
# ---------------------------------------------------------------------------


def test_releases_manifest_integrity() -> None:
    manifest = setup_tmux.load_manifest()
    assert manifest["schema_version"] == 1
    le = manifest["libevent"]
    assert le["version"] == "2.1.12"
    assert le["url"].startswith("https://")
    assert setup_tmux.normalize_sha256(le["sha256"]) == (
        "92e6de1be9ec176428fd2367677e61ceffc2ee1cb119035037a27d346b0403bb"
    )

    releases = manifest["releases"]
    assert len(releases) == 16
    assert releases[0]["version"] == "3.8"
    assert releases[-1]["version"] == "3.0a"

    expected_targets = {
        "linux-x86_64",
        "linux-arm64",
        "macos-x86_64",
        "macos-arm64",
    }
    for i, item in enumerate(releases):
        assert (
            setup_tmux.normalize_sha256(item["tarball_sha256"])
            == item["tarball_sha256"]
        )
        if "prebuilt" in item:
            assert set(item["prebuilt"].keys()) == expected_targets
            for digest in item["prebuilt"].values():
                assert setup_tmux.normalize_sha256(digest) == digest
        if i > 0:
            assert (
                setup_tmux.compare_versions(releases[i - 1]["version"], item["version"])
                > 0
            )


def test_detect_platform_maps_and_rejects() -> None:
    assert setup_tmux.detect_platform("linux", "x86_64") == (
        "linux",
        "amd64",
        "linux-x86_64",
    )
    assert setup_tmux.detect_platform("linux", "aarch64") == (
        "linux",
        "arm64",
        "linux-arm64",
    )
    assert setup_tmux.detect_platform("darwin", "x86_64") == (
        "macos",
        "amd64",
        "macos-x86_64",
    )
    assert setup_tmux.detect_platform("darwin", "arm64") == (
        "macos",
        "arm64",
        "macos-arm64",
    )
    with pytest.raises(setup_tmux.SetupTmuxError, match="unsupported OS"):
        setup_tmux.detect_platform("win32", "x86_64")
    with pytest.raises(setup_tmux.SetupTmuxError, match="unsupported architecture"):
        setup_tmux.detect_platform("linux", "riscv64")


def test_compare_versions_orders_lettered_releases() -> None:
    assert setup_tmux.compare_versions("3.8", "3.7c") == 1
    assert setup_tmux.compare_versions("3.7c", "3.7b") == 1
    assert setup_tmux.compare_versions("3.7a", "3.7") == 1
    assert setup_tmux.compare_versions("3.10", "3.8") == 1
    assert setup_tmux.compare_versions("3.3", "3.3a") == -1
    assert setup_tmux.compare_versions("3.5a", "3.5a") == 0


# ---------------------------------------------------------------------------
# Version-file parsing tests (.tmux-version, .tool-versions, mise.toml)
# ---------------------------------------------------------------------------


def test_parse_tmux_version_file(tmp_path: pathlib.Path) -> None:
    vf = tmp_path / ".tmux-version"
    vf.write_text(
        "\ufeff# comment line\n\n  3.8  # inline note\n3.7c\n", encoding="utf-8"
    )
    assert setup_tmux.parse_version_file(vf) == "3.8"


def test_parse_tool_versions_file(tmp_path: pathlib.Path) -> None:
    vf = tmp_path / ".tool-versions"
    vf.write_text("# tools\npython 3.12.0\ntmux 3.7c # pinned\n", encoding="utf-8")
    assert setup_tmux.parse_version_file(vf) == "3.7c"

    vf2 = tmp_path / ".tool-versions"
    vf2.write_text("vfox:libtmux/mise-tmux 3.5a\n", encoding="utf-8")
    assert setup_tmux.parse_version_file(vf2) == "3.5a"

    vf3 = tmp_path / ".tool-versions"
    vf3.write_text("node 22.0.0\n", encoding="utf-8")
    with pytest.raises(setup_tmux.SetupTmuxError, match="no tmux entry"):
        setup_tmux.parse_version_file(vf3)


@pytest.mark.parametrize("force_fallback", [False, True])
def test_parse_mise_toml_variants(force_fallback: bool) -> None:
    cases = [
        ('[tools]\ntmux = "3.8" # pin\n', "3.8"),
        ("[tools]\ntmux = '3.7c'\n", "3.7c"),
        ('[tools]\ntmux = { version = "3.5a", compile = true }\n', "3.5a"),
        ('[tools.tmux]\nversion = "3.6b"\ncompile = true\n', "3.6b"),
        ('[tools]\n"vfox:libtmux/mise-tmux" = "3.8"\n', "3.8"),
        ('[tools]\ntmux = ["3.7b", "3.5a"]\n', "3.7b"),
    ]
    for content, expected in cases:
        assert (
            setup_tmux.parse_mise_toml_version(content, force_fallback=force_fallback)
            == expected
        )

    with pytest.raises(setup_tmux.SetupTmuxError, match="no tmux version"):
        setup_tmux.parse_mise_toml_version(
            '[tools]\npython = "3.12"\n', force_fallback=force_fallback
        )


def test_parse_version_file_mise_toml_on_disk(tmp_path: pathlib.Path) -> None:
    vf = tmp_path / "mise.toml"
    vf.write_text('[tools.tmux]\nversion = "3.8"\n', encoding="utf-8")
    assert setup_tmux.parse_version_file(vf) == "3.8"


# ---------------------------------------------------------------------------
# Planning, routing, latest, preview, 3.9+, and git refs
# ---------------------------------------------------------------------------


def test_plan_routes_pinned_prebuilt_offline(tmp_path: pathlib.Path) -> None:
    for os_name, arch in [
        ("linux", "x86_64"),
        ("linux", "aarch64"),
        ("darwin", "x86_64"),
        ("darwin", "arm64"),
    ]:
        plan = setup_tmux.resolve_install_plan(
            version="3.8",
            fetcher=_no_net,
            git_resolver=_no_git,
            os_override=os_name,
            arch_override=arch,
            runner_temp=tmp_path,
        )
        assert plan["mode"] == "prebuilt"
        assert plan["source_kind"] == "prebuilt"
        assert plan["release"] == "3.8"
        assert plan["needs_deps"] is False
        assert plan["bundle_libevent"] is False
        assert plan["url"].startswith(
            "https://github.com/tmux/tmux-builds/releases/download/v3.8/"
        )
        assert setup_tmux.normalize_sha256(plan["source"]) == plan["source"]


def test_plan_routes_older_and_forced_source_offline(tmp_path: pathlib.Path) -> None:
    p_35a = setup_tmux.resolve_install_plan(
        version="3.5a",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert p_35a["mode"] == "source"
    assert p_35a["source_kind"] == "tarball"
    assert p_35a["bundle_libevent"] is True
    assert p_35a["needs_deps"] is True

    p_compile = setup_tmux.resolve_install_plan(
        version="3.8",
        compile_source=True,
        configure_args_raw="--disable-utf8proc",
        bundle_libevent="false",
        install_dependencies=False,
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert p_compile["mode"] == "source"
    assert p_compile["source_kind"] == "tarball"
    assert p_compile["bundle_libevent"] is False
    assert p_compile["needs_deps"] is False

    p_bundle = setup_tmux.resolve_install_plan(
        version="3.8",
        bundle_libevent="true",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert p_bundle["mode"] == "source"
    assert p_bundle["bundle_libevent"] is True


def test_plan_latest_excludes_preview_and_prerelease(tmp_path: pathlib.Path) -> None:
    pre_sha = "a" * 64

    def fake_fetch(url: str, allow_missing: bool) -> Any:
        if "tmux/tmux/releases?" in url:
            return [
                {"tag_name": "preview", "draft": False, "prerelease": False},
                {"tag_name": "3.10-rc1", "draft": False, "prerelease": True},
                {"tag_name": "3.9", "draft": False, "prerelease": False},
                {"tag_name": "3.8", "draft": False, "prerelease": False},
            ]
        if "tmux-builds/releases/tags/v3.9" in url:
            return {
                "assets": [
                    {
                        "name": "tmux-3.9-linux-x86_64.tar.gz",
                        "browser_download_url": "https://example.test/tmux-3.9-linux-x86_64.tar.gz",
                        "digest": f"sha256:{pre_sha}",
                    }
                ]
            }
        raise AssertionError(f"unexpected URL {url}")

    plan = setup_tmux.resolve_install_plan(
        version="",
        fetcher=fake_fetch,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert plan["release"] == "3.9"
    assert plan["mode"] == "prebuilt"
    assert plan["source"] == pre_sha

    # Offline fallback returns newest pinned stable release (3.8).
    offline_plan = setup_tmux.resolve_install_plan(
        version="latest",
        fetcher=lambda _u, _a: None,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert offline_plan["release"] == "3.8"
    assert offline_plan["mode"] == "prebuilt"


def test_plan_preview_and_39_api_rules(tmp_path: pathlib.Path) -> None:
    prev_sha = "b" * 64
    plan = setup_tmux.resolve_install_plan(
        version="preview",
        fetcher=lambda _u, _a: {
            "assets": [
                {
                    "name": "LICENSES.tar.gz",
                    "browser_download_url": "https://example.test/LICENSES.tar.gz",
                    "digest": None,
                },
                {
                    "name": "tmux-20261201-deadbeef-macos-arm64.tar.gz",
                    "browser_download_url": "https://example.test/tmux-20261201-deadbeef-macos-arm64.tar.gz",
                    "digest": f"sha256:{prev_sha}",
                },
            ]
        },
        git_resolver=_no_git,
        os_override="darwin",
        arch_override="arm64",
        runner_temp=tmp_path,
    )
    assert plan["mode"] == "prebuilt"
    assert plan["source"] == prev_sha
    assert plan["cache_key"] == f"tmux-prebuilt-v1-macos-arm64-preview-{prev_sha[:16]}"

    # Missing digest on preview fails closed.
    with pytest.raises(setup_tmux.SetupTmuxError, match="SHA-256"):
        setup_tmux.resolve_install_plan(
            version="preview",
            fetcher=lambda _u, _a: {
                "assets": [
                    {
                        "name": "tmux-20261201-deadbeef-linux-x86_64.tar.gz",
                        "browser_download_url": "https://example.test/p.tar.gz",
                        "digest": None,
                    }
                ]
            },
            git_resolver=_no_git,
            os_override="linux",
            arch_override="x86_64",
            runner_temp=tmp_path,
        )

    # HTTP URL for 3.9 tarball is rejected.
    with pytest.raises(setup_tmux.SetupTmuxError, match="not found"):
        setup_tmux.resolve_install_plan(
            version="3.9",
            fetcher=lambda url, _a: (
                None
                if "tmux-builds" in url
                else {
                    "assets": [
                        {
                            "name": "tmux-3.9.tar.gz",
                            "browser_download_url": "http://insecure.example/tmux-3.9.tar.gz",
                            "digest": f"sha256:{'c' * 64}",
                        }
                    ]
                }
            ),
            git_resolver=_no_git,
            os_override="linux",
            arch_override="x86_64",
            runner_temp=tmp_path,
        )

    # Preview with compile=true fails cleanly.
    with pytest.raises(setup_tmux.SetupTmuxError, match="cannot compile 'preview'"):
        setup_tmux.resolve_install_plan(
            version="preview",
            compile_source=True,
            fetcher=_no_net,
            git_resolver=_no_git,
            os_override="linux",
            arch_override="x86_64",
            runner_temp=tmp_path,
        )


def test_plan_git_commit_and_branch_resolution(tmp_path: pathlib.Path) -> None:
    commit = "ce276a1d26271725d8164967cccba4ed11fe2bec"
    # Full 40-hex commit resolves offline via resolve_git_commit without calling subprocess.
    plan = setup_tmux.resolve_install_plan(
        version=f"rev:{commit}",
        fetcher=_no_net,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert plan["mode"] == "source"
    assert plan["source_kind"] == "git"
    assert plan["source"] == commit
    assert plan["repo"] == setup_tmux.TMUX_REPO

    seen: list[tuple[str, str, str | None]] = []

    def fake_git(repo: str, ref: str, kind: str | None) -> str:
        seen.append((repo, ref, kind))
        return commit

    p_branch = setup_tmux.resolve_install_plan(
        version="branch:master",
        fetcher=_no_net,
        git_resolver=fake_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert seen == [(setup_tmux.TMUX_REPO, "master", "branch")]
    assert p_branch["source"] == commit


# ---------------------------------------------------------------------------
# Two-tier immutable cache key stability & sensitivity
# ---------------------------------------------------------------------------


def test_prebuilt_cache_key_independent_of_runner_image(
    tmp_path: pathlib.Path,
) -> None:
    p1 = setup_tmux.resolve_install_plan(
        version="3.8",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        os_abi="ubuntu-24.04",
        recipe_version="1",
        runner_temp=tmp_path,
    )
    p2 = setup_tmux.resolve_install_plan(
        version="3.8",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        os_abi="ubuntu-26.04",
        recipe_version="2",
        runner_temp=tmp_path,
    )
    assert p1["cache_key"] == p2["cache_key"]
    assert p1["cache_key"] == ("tmux-prebuilt-v1-linux-amd64-3.8-147849ff18b62a8a")

    # Custom prefixes get a distinct -p<sha8> suffix so actions/cache paths match.
    p_custom_a = setup_tmux.resolve_install_plan(
        version="3.8",
        prefix=str(tmp_path / "custom-a"),
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    p_custom_b = setup_tmux.resolve_install_plan(
        version="3.8",
        prefix=str(tmp_path / "custom-b"),
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    assert p_custom_a["cache_key"].startswith(p1["cache_key"] + "-p")
    assert len(p_custom_a["cache_key"].rsplit("-p", 1)[1]) == 8
    assert p_custom_a["cache_key"] != p_custom_b["cache_key"]


def test_detect_os_abi_reads_os_release(tmp_path: pathlib.Path) -> None:
    os_release = tmp_path / "os-release"
    os_release.write_text(
        'NAME="Ubuntu"\nID=ubuntu\nVERSION_ID="26.04"\n',
        encoding="utf-8",
    )
    assert (
        setup_tmux.detect_os_abi("linux", os_release_path=os_release) == "ubuntu-26.04"
    )


def test_source_cache_key_sensitivity(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    p_a = tmp_path / "a.patch"
    p_b = tmp_path / "b.patch"
    p_a.write_text("--- a\n+++ b\n", encoding="utf-8")
    p_b.write_text("--- c\n+++ d\n", encoding="utf-8")

    def make_key(**overrides: Any) -> str:
        kwargs: dict[str, Any] = {
            "version": "3.5a",
            "compile_source": False,
            "configure_args_raw": "--disable-utf8proc",
            "patches_raw": f"{p_a}\n{p_b}",
            "bundle_libevent": "auto",
            "fetcher": _no_net,
            "git_resolver": _no_git,
            "os_override": "linux",
            "arch_override": "x86_64",
            "os_abi": "ubuntu-24.04",
            "recipe_version": "1",
            "runner_temp": tmp_path,
        }
        kwargs.update(overrides)
        return setup_tmux.resolve_install_plan(**kwargs)["cache_key"]

    base = make_key()
    assert base.startswith("tmux-source-v1-linux-amd64-ubuntu-24.04-3.5a-")
    assert len(base.rsplit("-", 1)[1]) == 16
    assert base == make_key()

    # Weekly GitHub runner ImageVersion rollouts must NOT bust source caches.
    monkeypatch.setenv("ImageVersion", "20261122.9.1")
    k_img1 = setup_tmux.resolve_install_plan(
        version="3.5a",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        os_abi="ubuntu-26.04",
        recipe_version="1",
        runner_temp=tmp_path,
    )["cache_key"]
    monkeypatch.setenv("ImageVersion", "20261129.15.1")
    k_img2 = setup_tmux.resolve_install_plan(
        version="3.5a",
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        os_abi="ubuntu-26.04",
        recipe_version="1",
        runner_temp=tmp_path,
    )["cache_key"]
    assert k_img1 == k_img2

    # Changing ANY real ABI or build input dimension must change the cache key.
    assert make_key(os_abi="ubuntu-26.04") != base
    assert make_key(arch_override="aarch64") != base
    assert make_key(configure_args_raw="--enable-sixel") != base
    assert make_key(patches_raw=f"{p_b}\n{p_a}") != base  # patch order matters
    assert make_key(bundle_libevent="false") != base
    assert make_key(recipe_version="2") != base
    assert make_key(version="3.4") != base
    assert make_key(prefix=str(tmp_path / "alt-prefix")).startswith(base + "-p")

    # Changing bundled libevent SHA-256 invalidates bundled builds but not system-libevent builds.
    alt_manifest = json.loads(json.dumps(setup_tmux.load_manifest()))
    alt_manifest["libevent"]["sha256"] = "f" * 64
    assert make_key(manifest=alt_manifest) != base
    assert make_key(bundle_libevent="false", manifest=alt_manifest) == make_key(
        bundle_libevent="false"
    )


# ---------------------------------------------------------------------------
# Option validation tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_arg",
    [
        "--prefix=/tmp/evil",
        "--prefix",
        "-prefix=/tmp/evil",
        "-prefix",
        "--pre=/tmp/evil",
        "--pref=/tmp/evil",
        "--prefi=/tmp/evil",
        "--exec-prefix=/tmp/evil",
        "--bindir=/tmp/evil",
        "--sbindir=/tmp/evil",
        "--mandir=/tmp/evil",
        "--datadir=/tmp/evil",
        "--datarootdir=/tmp/evil",
    ],
)
def test_configure_args_refuses_install_dir_flags(bad_arg: str) -> None:
    with pytest.raises(setup_tmux.SetupTmuxError, match="install directory"):
        setup_tmux.parse_and_validate_configure_args(bad_arg)


def test_validation_rejects_bad_patches_repo_refs_and_booleans(
    tmp_path: pathlib.Path,
) -> None:
    with pytest.raises(setup_tmux.SetupTmuxError, match="local file paths only"):
        setup_tmux.parse_and_validate_patches("https://example.invalid/fix.patch")

    with pytest.raises(setup_tmux.SetupTmuxError, match="patch file not found"):
        setup_tmux.parse_and_validate_patches(str(tmp_path / "missing.patch"))

    empty = tmp_path / "empty.patch"
    empty.write_text("", encoding="utf-8")
    with pytest.raises(setup_tmux.SetupTmuxError, match="patch file is empty"):
        setup_tmux.parse_and_validate_patches(str(empty))

    for bad_repo in ["-u=evil", "ext::sh -c id", "helper::foo", "a\nb"]:
        with pytest.raises(setup_tmux.SetupTmuxError):
            setup_tmux.validate_repo(bad_repo)

    for bad_ref in [
        "--upload-pack=evil",
        "+refs/heads/main",
        "^HEAD",
        "foo..bar",
        "foo:bar",
        "foo bar",
        "",
    ]:
        with pytest.raises(setup_tmux.SetupTmuxError):
            setup_tmux.validate_ref(bad_ref)

    with pytest.raises(setup_tmux.SetupTmuxError, match="cannot specify both"):
        vf = tmp_path / ".tmux-version"
        vf.write_text("3.8\n", encoding="utf-8")
        setup_tmux.resolve_install_plan(
            version="3.8",
            version_file=str(vf),
            fetcher=_no_net,
            git_resolver=_no_git,
            runner_temp=tmp_path,
        )

    with pytest.raises(setup_tmux.SetupTmuxError, match="must be 'true' or 'false'"):
        setup_tmux.parse_bool("yes", "compile")

    with pytest.raises(setup_tmux.SetupTmuxError, match="bundle-libevent"):
        setup_tmux.parse_bundle_libevent("sometimes")


# ---------------------------------------------------------------------------
# Darwin ./configure flag tests
# ---------------------------------------------------------------------------


def test_darwin_configure_flags_all_versions() -> None:
    cfg_38 = "  LIBUTF8PROC --enable-utf8proc  --enable-jemalloc  "
    cfg_35 = "  LIBUTF8PROC --enable-utf8proc  "
    cfg_33 = "  --enable-utf8proc  must give --enable-utf8proc or --disable-utf8proc  "
    cfg_32 = "  --enable-utf8proc  --enable-static  "

    assert setup_tmux.darwin_configure_flags([], cfg_38, False, False) == [
        "--disable-utf8proc",
        "--disable-jemalloc",
    ]
    assert setup_tmux.darwin_configure_flags([], cfg_38, True, True) == [
        "--enable-utf8proc",
        "--enable-jemalloc",
    ]
    assert setup_tmux.darwin_configure_flags(["-enable-asan"], cfg_38, True, True) == [
        "--enable-utf8proc",
        "--disable-jemalloc",
    ]
    assert setup_tmux.darwin_configure_flags(
        ["-disable-utf8proc"], cfg_38, True, False
    ) == ["--disable-jemalloc"]
    assert setup_tmux.darwin_configure_flags([], cfg_35, False, False) == [
        "--disable-utf8proc"
    ]
    assert setup_tmux.darwin_configure_flags([], cfg_33, True, False) == [
        "--enable-utf8proc"
    ]
    assert setup_tmux.darwin_configure_flags([], cfg_33, False, False) == [
        "--disable-utf8proc"
    ]
    assert setup_tmux.darwin_configure_flags([], cfg_32, True, False) == []


# ---------------------------------------------------------------------------
# build.json validation & corruption rejection
# ---------------------------------------------------------------------------


def test_validate_cached_install_and_corruption_rejection(
    tmp_path: pathlib.Path,
) -> None:
    prefix = tmp_path / "tmux-prefix"
    binary = prefix / "bin" / "tmux"
    _make_fake_tmux(binary, "3.8")

    plan = setup_tmux.resolve_install_plan(
        version="3.8",
        prefix=str(prefix),
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    setup_tmux.write_build_metadata(prefix, plan, "3.8", binary)

    ok, ver, reason = setup_tmux.validate_cached_install(prefix, plan)
    assert ok is True
    assert ver == "3.8"
    assert reason == ""

    # Tamper with binary -> SHA-256 mismatch rejected.
    binary.write_text(
        binary.read_text(encoding="utf-8") + "# tamper\n", encoding="utf-8"
    )
    ok, ver, reason = setup_tmux.validate_cached_install(prefix, plan)
    assert ok is False
    assert ver is None
    assert "SHA-256 mismatch" in reason

    # Restore metadata, then tamper cache_key -> rejected.
    setup_tmux.write_build_metadata(prefix, plan, "3.8", binary)
    meta = json.loads((prefix / "build.json").read_text(encoding="utf-8"))
    meta["cache_key"] = "tmux-prebuilt-v1-linux-amd64-3.8-0000000000000000"
    (prefix / "build.json").write_text(json.dumps(meta), encoding="utf-8")
    ok, _, reason = setup_tmux.validate_cached_install(prefix, plan)
    assert ok is False
    assert "cache_key mismatch" in reason

    # Symlinked binary -> rejected.
    real_bin = tmp_path / "real-tmux"
    _make_fake_tmux(real_bin, "3.8")
    binary.unlink()
    binary.symlink_to(real_bin)
    setup_tmux.write_build_metadata(prefix, plan, "3.8", real_bin)
    ok, _, _ = setup_tmux.validate_cached_install(prefix, plan)
    assert ok is False


def test_validate_cli_deletes_corrupt_prefix_and_emits_outputs(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = tmp_path / "prefix"
    binary = prefix / "bin" / "tmux"
    _make_fake_tmux(binary, "3.8")
    plan = setup_tmux.resolve_install_plan(
        version="3.8",
        prefix=str(prefix),
        fetcher=_no_net,
        git_resolver=_no_git,
        os_override="linux",
        arch_override="x86_64",
        runner_temp=tmp_path,
    )
    setup_tmux.write_build_metadata(prefix, plan, "3.8", binary)
    plan_file = tmp_path / "plan.json"
    plan_file.write_text(json.dumps(plan), encoding="utf-8")

    gh_out = tmp_path / "gh_output.txt"
    gh_path = tmp_path / "gh_path.txt"
    monkeypatch.setenv("GITHUB_OUTPUT", str(gh_out))
    monkeypatch.setenv("GITHUB_PATH", str(gh_path))

    rc = setup_tmux.main(
        [
            "validate",
            "--plan-file",
            str(plan_file),
            "--add-to-path",
            "true",
            "--cache-hit",
            "true",
        ]
    )
    assert rc == 0
    out_map = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert out_map["valid"] == "true"
    assert out_map["version"] == "3.8"
    assert out_map["cache-hit"] == "true"
    assert str(binary.parent) in gh_path.read_text(encoding="utf-8")

    # Now corrupt build.json and verify validate deletes <prefix> and emits valid=false.
    (prefix / "build.json").write_text("{corrupt", encoding="utf-8")
    gh_out.write_text("", encoding="utf-8")
    rc = setup_tmux.main(
        [
            "validate",
            "--plan-file",
            str(plan_file),
            "--add-to-path",
            "false",
            "--cache-hit",
            "true",
        ]
    )
    assert rc == 0
    assert not prefix.exists()
    out_map2 = dict(
        line.split("=", 1) for line in gh_out.read_text(encoding="utf-8").splitlines()
    )
    assert out_map2["valid"] == "false"
    assert out_map2["cache-hit"] == "false"


# ---------------------------------------------------------------------------
# Safe tar extraction, HTTPS-only enforcement, apt retries, and action.yml audit
# ---------------------------------------------------------------------------


def test_safe_extract_tar_gz_accepts_regular_and_rejects_unsafe(
    tmp_path: pathlib.Path,
) -> None:
    good_tar = _make_tar_gz(
        tmp_path / "good.tar.gz",
        [
            ("bin", None, 0o755, "dir"),
            ("bin/tmux", b"#!/bin/sh\necho hi\n", 0o755, "file"),
            ("README.txt", b"hello\n", 0o644, "file"),
        ],
    )
    dest = tmp_path / "out-good"
    setup_tmux.safe_extract_tar_gz(good_tar, dest)
    assert (dest / "bin" / "tmux").is_file()
    assert os.access(dest / "bin" / "tmux", os.X_OK)
    assert not os.access(dest / "README.txt", os.X_OK)

    # Tar member mtimes must be preserved so GNU autotools does not re-run
    # autoconf/autoheader when configure appears older than configure.ac.
    mtime_tar = tmp_path / "mtimes.tar.gz"
    with tarfile.open(mtime_tar, mode="w:gz") as tf:
        for name, mtime in (
            ("configure", 1_600_000_200),
            ("configure.ac", 1_600_000_100),
        ):
            info = tarfile.TarInfo(name=name)
            info.mode = 0o644
            info.mtime = mtime
            payload = b"ok\n"
            info.size = len(payload)
            tf.addfile(info, io.BytesIO(payload))
    mtime_dest = tmp_path / "out-mtimes"
    setup_tmux.safe_extract_tar_gz(mtime_tar, mtime_dest)
    assert int((mtime_dest / "configure").stat().st_mtime) == 1_600_000_200
    assert int((mtime_dest / "configure.ac").stat().st_mtime) == 1_600_000_100
    assert (mtime_dest / "configure").stat().st_mtime > (
        mtime_dest / "configure.ac"
    ).stat().st_mtime

    traversal = _make_tar_gz(
        tmp_path / "trav.tar.gz", [("../escape", b"bad", 0o644, "file")]
    )
    with pytest.raises(setup_tmux.SetupTmuxError, match="path traversal"):
        setup_tmux.safe_extract_tar_gz(traversal, tmp_path / "out-trav")

    absolute = _make_tar_gz(
        tmp_path / "abs.tar.gz", [("/etc/evil", b"bad", 0o644, "file")]
    )
    with pytest.raises(setup_tmux.SetupTmuxError, match="path traversal"):
        setup_tmux.safe_extract_tar_gz(absolute, tmp_path / "out-abs")

    symlink = _make_tar_gz(
        tmp_path / "sym.tar.gz", [("bin/tmux", b"/etc/passwd", 0o777, "symlink")]
    )
    with pytest.raises(setup_tmux.SetupTmuxError, match="symlink/hardlink"):
        setup_tmux.safe_extract_tar_gz(symlink, tmp_path / "out-sym")

    hardlink = _make_tar_gz(
        tmp_path / "lnk.tar.gz", [("bin/tmux", b"/etc/passwd", 0o644, "hardlink")]
    )
    with pytest.raises(setup_tmux.SetupTmuxError, match="symlink/hardlink"):
        setup_tmux.safe_extract_tar_gz(hardlink, tmp_path / "out-lnk")


def test_https_only_enforcement(tmp_path: pathlib.Path) -> None:
    with pytest.raises(setup_tmux.SetupTmuxError, match="non-HTTPS"):
        setup_tmux.download_https_verified(
            "http://example.invalid/tmux.tar.gz",
            tmp_path / "out.tar.gz",
            "a" * 64,
        )

    handler = setup_tmux._HttpsOnlyRedirectHandler()
    req = urllib.request.Request("https://example.invalid/start")
    with pytest.raises(setup_tmux.SetupTmuxError, match="non-HTTPS redirect"):
        handler.redirect_request(
            req, None, 302, "Found", {}, "http://downgrade.invalid/x"
        )


def test_apt_mirror_rotation_and_retry(tmp_path: pathlib.Path) -> None:
    assert setup_tmux.rotate_mirrors("m1\nm2\nm3\n") == "m2\nm3\nm1\n"
    assert setup_tmux.privileged_cmd(["apt-get", "update"], root=False) == [
        "sudo",
        "apt-get",
        "update",
    ]
    assert setup_tmux.privileged_cmd(["apt-get", "update"], root=True) == [
        "apt-get",
        "update",
    ]

    mirrors = tmp_path / "apt-mirrors.txt"
    mirrors.write_text("mirror-a\nmirror-b\n", encoding="utf-8")
    statuses = iter([100, 0])
    rotated_inputs: list[str] = []
    seen_cmds: list[list[str]] = []

    def fake_exec(cmd: list[str], *, stdin: str | None = None) -> int:
        if stdin is not None:
            rotated_inputs.append(stdin)
            mirrors.write_text(stdin, encoding="utf-8")
            return 0
        seen_cmds.append(list(cmd))
        return next(statuses)

    setup_tmux.run_apt_with_retries(
        ["update"], timeout=10, mirrors=mirrors, root=True, execute=fake_exec
    )
    assert rotated_inputs == ["mirror-b\nmirror-a\n"]
    assert seen_cmds and "DEBIAN_FRONTEND=noninteractive" in seen_cmds[0]
    assert "NEEDRESTART_MODE=l" in seen_cmds[0]
    assert "NEEDRESTART_SUSPEND=1" in seen_cmds[0]


def test_missing_os_packages_skips_present_tools_and_unneeded_autotools() -> None:
    present_tools = {"gcc", "make", "bison", "pkg-config"}
    tarball_plan = {
        "os": "linux",
        "arch": "amd64",
        "source_kind": "tarball",
        "patches": [],
        "bundle_libevent": True,
    }
    assert (
        setup_tmux.missing_linux_packages(
            tarball_plan,
            which=lambda cmd: f"/usr/bin/{cmd}" if cmd in present_tools else None,
            dpkg_installed=lambda _pkg: False,
            pkg_config_exists=lambda pkg: pkg == "ncursesw",
            has_libc_headers=lambda: True,
        )
        == []
    )

    git_plan = {**tarball_plan, "source_kind": "git", "bundle_libevent": False}
    assert setup_tmux.missing_linux_packages(
        git_plan,
        which=lambda cmd: f"/usr/bin/{cmd}" if cmd in present_tools else None,
        dpkg_installed=lambda _pkg: False,
        pkg_config_exists=lambda pkg: pkg == "ncursesw",
        has_libevent=lambda: False,
        has_libc_headers=lambda: True,
    ) == ["autoconf", "automake", "libevent-dev"]

    assert (
        setup_tmux.missing_macos_formulae(
            tarball_plan,
            which=lambda cmd: (
                "/opt/homebrew/bin/pkg-config" if cmd == "pkg-config" else None
            ),
        )
        == []
    )
    assert setup_tmux.missing_macos_formulae(
        git_plan,
        which=lambda _cmd: None,
        has_libevent=lambda: False,
    ) == ["pkg-config", "autoconf", "automake", "libevent"]


def test_action_yml_security_and_contract() -> None:
    action_text = (REPO_ROOT / "action.yml").read_text(encoding="utf-8")
    # Never interpolate ${{ inputs.* }} inside run: lines.
    in_run = False
    for line in action_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("run:"):
            in_run = True
            assert "inputs." not in stripped
            if not stripped.endswith(("|", ">", "|-", ">-")):
                in_run = False
        elif in_run:
            if line and not line.startswith(" "):
                in_run = False
            else:
                assert "${{" not in line, f"expression inside run block: {line}"

    # Verify SHA-pinned actions/cache v6.1.0 and zero GITHUB_ENV/MISE_* leaks in steps or script.
    runs_section = action_text.split("\nruns:\n", 1)[1]
    script_text = (REPO_ROOT / "scripts" / "setup_tmux.py").read_text(encoding="utf-8")
    assert (
        "actions/cache/restore@55cc8345863c7cc4c66a329aec7e433d2d1c52a9" in runs_section
    )
    assert "actions/cache/save@55cc8345863c7cc4c66a329aec7e433d2d1c52a9" in runs_section
    assert "GITHUB_ENV" not in runs_section
    assert "GITHUB_ENV" not in script_text
    assert "MISE_" not in runs_section
    assert "MISE_" not in script_text

    # Verify deterministic sha256_file helper matches hashlib directly.
    sample = REPO_ROOT / "releases.json"
    assert (
        setup_tmux.sha256_file(sample)
        == hashlib.sha256(sample.read_bytes()).hexdigest()
    )


def test_plan_bare_branch_name_and_unknown_ref(tmp_path: pathlib.Path) -> None:
    sha = "a" * 40

    def fake_git(repo: str, ref: str, kind: str | None) -> str:
        if ref in ("master", "release_3.8a") and kind == "ref":
            return sha
        raise setup_tmux.SetupTmuxError(f"{repo} has no ref matching {ref!r}")

    for bare in ("master", "release_3.8a"):
        plan = setup_tmux.resolve_install_plan(
            version=bare,
            fetcher=_no_net,
            git_resolver=fake_git,
            os_override="linux",
            arch_override="x86_64",
            runner_temp=tmp_path,
        )
        assert plan["mode"] == "source"
        assert plan["source_kind"] == "git"
        assert plan["git_ref"] == bare
        assert plan["source"] == sha
        assert plan["bundle_libevent"] is True

    with pytest.raises(setup_tmux.SetupTmuxError, match="unknown tmux version"):
        setup_tmux.resolve_install_plan(
            version="not-a-real-ref",
            fetcher=_no_net,
            git_resolver=fake_git,
            os_override="linux",
            arch_override="x86_64",
            runner_temp=tmp_path,
        )
