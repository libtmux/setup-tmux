"""Self-contained Python 3.10+ engine for the libtmux/setup-tmux GitHub Action.

Subcommands:
- `plan`: resolve version/version-file, validate options, resolve prebuilt vs
  source targets and git commits, and emit deterministic prefix and cache key.
- `validate`: verify a restored cache against build.json, binary SHA-256,
  `tmux -V`, and an isolated daemon smoke probe; clean up invalid entries.
- `install-deps`: install missing OS build packages on source cache misses.
- `install`: download/verify prebuilt binaries or compile tmux from source
  (tarball or git) with optional patches and static libevent 2.1.12.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import pathlib
import platform
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    JsonFetcher = Callable[[str, bool], Any]

try:
    import tomllib  # type: ignore[import-not-found]
except ModuleNotFoundError:  # Python 3.10 fallback
    tomllib = None  # type: ignore[assignment]

TMUX_REPO = "https://github.com/tmux/tmux.git"
TMUX_RELEASES_API = "https://api.github.com/repos/tmux/tmux/releases?per_page=30"
TMUX_PREVIEW_API = "https://api.github.com/repos/tmux/tmux-builds/releases/tags/preview"
TMUX_TARBALL_BASE = "https://github.com/tmux/tmux/releases/download"
TMUX_BUILDS_BASE = "https://github.com/tmux/tmux-builds/releases/download"
USER_AGENT = "libtmux-setup-tmux/0.1.0"

APT_MIRRORS = pathlib.Path("/etc/apt/apt-mirrors.txt")
APT_ATTEMPTS = 3
APT_TIMEOUT = 180
APT_KILL_AFTER = 10

GIT_ENV_STRIP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE",
)

DISALLOWED_CONFIGURE_FLAGS = frozenset(
    {
        "pre",
        "pref",
        "prefi",
        "prefix",
        "exec-prefix",
        "bindir",
        "sbindir",
        "mandir",
        "datadir",
        "datarootdir",
    }
)

_RELEASE_RE = re.compile(r"^(\d+)\.(\d+)([a-z]?)$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")
_REF_PREFIX_RE = re.compile(r"^(ref|branch|tag|rev):(.+)$")
_URL_SCHEME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*://")
_REMOTE_HELPER_RE = re.compile(r"^[^/]+::")
_UNSAFE_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f\s]")
_SLUG_BAD_RE = re.compile(r"[^A-Za-z0-9._-]+")
_TOML_SECTION_RE = re.compile(r"^\[([^\[\]]+)\]\s*$")
_TOML_ASSIGN_RE = re.compile(r'^("[^"]+"|\'[^\']+\'|[A-Za-z0-9_.:/-]+)\s*=\s*(.+)$')

MANIFEST_PATH = pathlib.Path(__file__).resolve().parent.parent / "releases.json"
BUILD_RECIPE_VERSION = "1"


class SetupTmuxError(RuntimeError):
    """Actionable failure during planning, validation, or installation."""


def load_manifest(path: pathlib.Path = MANIFEST_PATH) -> dict[str, Any]:
    """Load and return the canonical releases.json manifest."""
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("releases"), list):
        raise SetupTmuxError(f"invalid releases manifest: {path}")
    return data


def sha256_file(path: pathlib.Path) -> str:
    """Compute lowercase 64-hex SHA-256 of a file using chunked reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def normalize_sha256(digest: Any) -> str | None:
    """Normalize a 64-hex SHA-256 digest (optional `sha256:` prefix)."""
    if not isinstance(digest, str):
        return None
    cleaned = digest.strip().lower().removeprefix("sha256:")
    if _HEX64_RE.fullmatch(cleaned):
        return cleaned
    return None


def require_sha256(digest: Any, label: str, hint: str) -> str:
    """Validate and return a 64-hex SHA-256 digest or raise SetupTmuxError."""
    hex_digest = normalize_sha256(digest)
    if hex_digest is None:
        raise SetupTmuxError(f"missing or invalid SHA-256 digest for {label} ({hint})")
    return hex_digest


def parse_bool(value: Any, name: str, *, default: bool = False) -> bool:
    """Parse an action boolean input strictly (`true`, `false`, or empty)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        raise SetupTmuxError(
            f"option '{name}' must be 'true' or 'false', got {value!r}"
        )
    cleaned = value.strip().lower()
    if cleaned == "":
        return default
    if cleaned == "true":
        return True
    if cleaned == "false":
        return False
    raise SetupTmuxError(f"option '{name}' must be 'true' or 'false', got {value!r}")


def parse_bundle_libevent(value: str | None) -> str:
    """Validate `bundle-libevent` (`auto`, `true`, or `false`)."""
    if value is None or value.strip() == "":
        return "auto"
    cleaned = value.strip().lower()
    if cleaned in ("auto", "true", "false"):
        return cleaned
    raise SetupTmuxError(
        f"option 'bundle-libevent' must be 'auto', 'true', or 'false', got {value!r}"
    )


def detect_platform(
    os_override: str | None = None, arch_override: str | None = None
) -> tuple[str, str, str]:
    """Return `(os_name, cache_arch, prebuilt_target)` for the current host."""
    raw_os = (os_override or sys.platform).lower()
    if raw_os.startswith("linux"):
        os_name = "linux"
    elif raw_os in ("darwin", "macos"):
        os_name = "macos"
    else:
        raise SetupTmuxError(f"unsupported OS {raw_os!r}: tmux requires linux or macos")

    raw_arch = (arch_override or platform.machine()).lower()
    if raw_arch in ("x86_64", "amd64"):
        cache_arch = "amd64"
        prebuilt_arch = "x86_64"
    elif raw_arch in ("arm64", "aarch64"):
        cache_arch = "arm64"
        prebuilt_arch = "arm64"
    else:
        raise SetupTmuxError(
            f"unsupported architecture {raw_arch!r}: expected amd64/x86_64 or arm64/aarch64"
        )

    return os_name, cache_arch, f"{os_name}-{prebuilt_arch}"


def detect_os_abi(
    os_name: str,
    *,
    os_release_path: pathlib.Path = pathlib.Path("/etc/os-release"),
) -> str:
    """Return a stable OS ABI tag (`ubuntu-26.04`, `macos-15`) for source caches.

    Avoids GitHub's weekly `ImageVersion` patch numbers so rolling runner
    images keep valid cache hits; `validate` still probes restored binaries.
    """
    if os_name == "macos":
        mac_ver = platform.mac_ver()[0]
        major = mac_ver.split(".")[0] if mac_ver else ""
        return f"macos-{major}" if major.isdigit() else "macos"
    if os_name == "linux":
        if os_release_path.is_file():
            info: dict[str, str] = {}
            for line in os_release_path.read_text(
                encoding="utf-8", errors="replace"
            ).splitlines():
                if "=" in line and not line.lstrip().startswith("#"):
                    key, val = line.split("=", 1)
                    info[key.strip()] = val.strip().strip('"').strip("'")
            distro = info.get("ID", "").lower()
            ver = info.get("VERSION_ID", "").lower()
            if distro and ver:
                return f"{distro}-{ver}"
            if distro:
                return distro
        image_os = (os.environ.get("ImageOS") or "").strip().lower()
        return image_os or "linux"
    return os_name or "unknown"


def parse_release_version(version: str) -> tuple[int, int, str] | None:
    """Parse a tmux release string like `3.8` or `3.7c` into a sortable tuple."""
    match = _RELEASE_RE.fullmatch(version)
    if not match:
        return None
    return int(match.group(1)), int(match.group(2)), match.group(3)


def is_release_version(version: str) -> bool:
    """Return True if `version` matches tmux's release numbering (`3.8`, `3.5a`)."""
    return parse_release_version(version) is not None


def compare_versions(a: str, b: str) -> int:
    """Compare two tmux version strings (-1, 0, or 1)."""
    pa = parse_release_version(a)
    pb = parse_release_version(b)
    if pa is None or pb is None:
        if a == b:
            return 0
        return -1 if a < b else 1
    if pa == pb:
        return 0
    return -1 if pa < pb else 1


def slugify(value: str) -> str:
    """Sanitize a version or git ref into one safe cache-key/path segment."""
    cleaned = _SLUG_BAD_RE.sub("_", value).strip("_")
    return cleaned[:48] if cleaned else "ref"


def validate_ref(ref: str) -> str:
    """Validate a git ref against option injection and unsafe syntax."""
    if not ref:
        raise SetupTmuxError("git ref must be a non-empty string")
    if ref[0] in ("-", "+", "^"):
        raise SetupTmuxError(
            f"invalid git ref {ref!r}: must not start with '-', '+', or '^'"
        )
    if _UNSAFE_CONTROL_RE.search(ref):
        raise SetupTmuxError(
            f"invalid git ref {ref!r}: must not contain whitespace or control characters"
        )
    if ".." in ref:
        raise SetupTmuxError(f"invalid git ref {ref!r}: must not contain '..'")
    if ":" in ref:
        raise SetupTmuxError(f"invalid git ref {ref!r}: must not contain ':'")
    return ref


def parse_ref(version: str) -> tuple[str | None, str | None]:
    """Parse `ref:`/`branch:`/`tag:`/`rev:` prefixes or bare 40-hex SHAs."""
    match = _REF_PREFIX_RE.fullmatch(version)
    if match:
        return match.group(1), validate_ref(match.group(2))
    if _COMMIT_RE.fullmatch(version.lower()):
        return "rev", version.lower()
    return None, None


def validate_repo(repo: str) -> str:
    """Validate a git repository URL against option and remote-helper injection."""
    if not repo:
        raise SetupTmuxError("repo must be a non-empty string")
    if repo.startswith("-"):
        raise SetupTmuxError(f"invalid repo {repo!r}: must not start with '-'")
    if "\x00" in repo or "\r" in repo or "\n" in repo:
        raise SetupTmuxError("invalid repo: must not contain NUL or newline characters")
    if _REMOTE_HELPER_RE.match(repo):
        raise SetupTmuxError(
            f"invalid repo {repo!r}: git remote helper syntax ('::') is not allowed"
        )
    return repo


def parse_and_validate_configure_args(raw: str) -> list[str]:
    """Shell-split `configure-args` and reject install-directory overrides."""
    if not raw or not raw.strip():
        return []
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise SetupTmuxError(
            "configure-args must not contain NUL or newline characters"
        )
    try:
        args = shlex.split(raw)
    except ValueError as exc:
        raise SetupTmuxError(f"invalid configure-args: {exc}") from exc

    validated: list[str] = []
    for arg in args:
        if not arg:
            raise SetupTmuxError("configure-args entries must be non-empty")
        if "\x00" in arg or "\r" in arg or "\n" in arg:
            raise SetupTmuxError(
                "configure-args must not contain NUL or newline characters"
            )
        if arg.startswith("-"):
            flag = arg.split("=", 1)[0]
            stripped = flag[2:] if flag.startswith("--") else flag[1:]
            if stripped in DISALLOWED_CONFIGURE_FLAGS:
                raise SetupTmuxError(
                    f"configure-args must not override install directory ({arg!r}): "
                    "use the 'prefix' input instead"
                )
        validated.append(arg)
    return validated


def parse_and_validate_patches(
    raw: str, *, base_dir: pathlib.Path | None = None
) -> list[dict[str, str]]:
    """Parse newline-separated local patch paths, verify existence, and hash them."""
    if not raw or not raw.strip():
        return []
    if "\x00" in raw:
        raise SetupTmuxError("patches must not contain NUL characters")

    root = base_dir if base_dir is not None else pathlib.Path.cwd()
    entries: list[dict[str, str]] = []
    for line in raw.splitlines():
        item = line.strip()
        if not item:
            continue
        if _URL_SCHEME_RE.match(item):
            raise SetupTmuxError(
                f"option 'patches' accepts local file paths only, not URLs: {item}"
            )
        path = pathlib.Path(item).expanduser()
        if not path.is_absolute():
            path = root / path
        resolved = path.resolve()
        if not resolved.exists() or not resolved.is_file():
            raise SetupTmuxError(f"patch file not found: {resolved}")
        if resolved.stat().st_size == 0:
            raise SetupTmuxError(f"patch file is empty: {resolved}")
        entries.append({"path": str(resolved), "sha256": sha256_file(resolved)})
    return entries


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted `#` comment from a single TOML line."""
    in_double = False
    in_single = False
    escaped = False
    out: list[str] = []
    for ch in line:
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            out.append(ch)
        elif in_single:
            if ch == "'":
                in_single = False
            out.append(ch)
        else:
            if ch == "#":
                break
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            out.append(ch)
    return "".join(out).strip()


def _unquote_toml_string(token: str) -> str | None:
    token = token.strip()
    if len(token) >= 2 and token[0] == '"' and token[-1] == '"':
        return bytes(token[1:-1], "utf-8").decode("unicode_escape")
    if len(token) >= 2 and token[0] == "'" and token[-1] == "'":
        return token[1:-1]
    return None


def _parse_mise_toml_fallback(text: str) -> str | None:
    """Minimal stdlib TOML reader for Python 3.10 when tomllib is absent."""
    section = ""
    tools_simple: dict[str, str] = {}
    tools_tmux_version: str | None = None

    for raw_line in text.splitlines():
        line = _strip_toml_comment(raw_line)
        if not line:
            continue
        sec_m = _TOML_SECTION_RE.match(line)
        if sec_m:
            section = sec_m.group(1).strip()
            continue
        assign_m = _TOML_ASSIGN_RE.match(line)
        if not assign_m:
            continue
        raw_key = assign_m.group(1).strip()
        key = _unquote_toml_string(raw_key) or raw_key
        raw_val = assign_m.group(2).strip()

        if section == "tools" and key in ("tmux", "vfox:libtmux/mise-tmux"):
            simple = _unquote_toml_string(raw_val)
            if simple is not None:
                tools_simple[key] = simple
            elif raw_val.startswith("{") and raw_val.endswith("}"):
                inner = raw_val[1:-1]
                for part in inner.split(","):
                    pm = _TOML_ASSIGN_RE.match(part.strip())
                    if pm and pm.group(1).strip() == "version":
                        ver = _unquote_toml_string(pm.group(2).strip())
                        if ver:
                            tools_simple[key] = ver
                            break
            elif raw_val.startswith("[") and raw_val.endswith("]"):
                for part in raw_val[1:-1].split(","):
                    ver = _unquote_toml_string(part.strip())
                    if ver:
                        tools_simple[key] = ver
                        break
        elif (
            section in ("tools.tmux", 'tools."vfox:libtmux/mise-tmux"')
            and key == "version"
        ):
            ver = _unquote_toml_string(raw_val)
            if ver and (section == "tools.tmux" or tools_tmux_version is None):
                tools_tmux_version = ver

    if tools_tmux_version:
        return tools_tmux_version
    return tools_simple.get("tmux") or tools_simple.get("vfox:libtmux/mise-tmux")


def parse_mise_toml_version(text: str, *, force_fallback: bool = False) -> str:
    """Extract the tmux version from a `mise.toml` file."""
    cleaned = text.lstrip("\ufeff")
    if tomllib is not None and not force_fallback:
        try:
            data = tomllib.loads(cleaned)
        except Exception as exc:
            raise SetupTmuxError(f"failed to parse mise.toml: {exc}") from exc
        tools = data.get("tools")
        if isinstance(tools, dict):
            for key in ("tmux", "vfox:libtmux/mise-tmux"):
                entry = tools.get(key)
                if isinstance(entry, str) and entry.strip():
                    return entry.strip()
                if isinstance(entry, dict):
                    ver = entry.get("version")
                    if isinstance(ver, str) and ver.strip():
                        return ver.strip()
                if isinstance(entry, list):
                    for item in entry:
                        if isinstance(item, str) and item.strip():
                            return item.strip()
        raise SetupTmuxError("no tmux version found under [tools] in mise.toml")

    version = _parse_mise_toml_fallback(cleaned)
    if not version or not version.strip():
        raise SetupTmuxError("no tmux version found under [tools] in mise.toml")
    return version.strip()


def parse_version_file(path: pathlib.Path) -> str:
    """Read a `.tmux-version`, `.tool-versions`, or `mise.toml` file."""
    if not path.exists() or not path.is_file():
        raise SetupTmuxError(f"version-file not found: {path}")
    text = path.read_text(encoding="utf-8").lstrip("\ufeff")
    name = path.name

    if name.endswith(".toml"):
        return parse_mise_toml_version(text)

    if name == ".tool-versions" or name.endswith(".tool-versions"):
        for line in text.splitlines():
            stripped = line.split("#", 1)[0].strip()
            if not stripped:
                continue
            parts = stripped.split()
            if len(parts) >= 2 and parts[0] in ("tmux", "vfox:libtmux/mise-tmux"):
                return parts[1].strip()
        raise SetupTmuxError(f"no tmux entry found in {path}")

    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if stripped:
            return stripped
    raise SetupTmuxError(f"version-file {path} contains no version")


class _HttpsOnlyRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse any HTTP redirect that downgrades away from HTTPS."""

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not resolved.startswith("https://"):
            raise SetupTmuxError(
                f"refusing non-HTTPS redirect from {req.full_url} to {resolved}"
            )
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _https_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(_HttpsOnlyRedirectHandler())


def fetch_github_json(
    url: str,
    allow_missing: bool = False,
    *,
    github_token: str | None = None,
) -> Any:
    """Fetch JSON from the GitHub API over HTTPS with process-local auth."""
    if not url.startswith("https://"):
        raise SetupTmuxError(f"refusing non-HTTPS GitHub API URL: {url}")

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
        "X-GitHub-Api-Version": "2022-11-28",
    }
    token = (
        github_token if github_token is not None else os.environ.get("GITHUB_TOKEN", "")
    )
    parsed = urllib.parse.urlparse(url)
    if token and parsed.hostname == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"

    opener = _https_opener()
    last_err: Exception | None = None
    for attempt in range(1, 4):
        req = urllib.request.Request(url, headers=headers)
        try:
            with opener.open(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            if exc.code == 404 and allow_missing:
                return None
            if exc.code in (500, 502, 503, 504) and attempt < 3:
                time.sleep(attempt)
                last_err = exc
                continue
            if allow_missing and exc.code in (403, 429):
                return None
            hint = ""
            if exc.code in (403, 429):
                hint = (
                    " (GitHub API rate limit; provide github-token or use a "
                    "pinned tmux release)"
                )
            raise SetupTmuxError(f"GET {url} returned HTTP {exc.code}{hint}") from exc
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
            if attempt < 3:
                time.sleep(attempt)
                last_err = exc
                continue
            if allow_missing:
                return None
            raise SetupTmuxError(f"GET {url} failed: {exc}") from exc

    if allow_missing:
        return None
    raise SetupTmuxError(f"GET {url} failed: {last_err}")


def download_https_verified(
    url: str, destination: pathlib.Path, expected_sha256: str
) -> None:
    """Download an archive over HTTPS only and verify its 64-hex SHA-256."""
    if not url.startswith("https://"):
        raise SetupTmuxError(f"refusing non-HTTPS download URL: {url}")
    expected = require_sha256(expected_sha256, url, "expected 64-hex SHA-256")
    opener = _https_opener()
    last_err: Exception | None = None

    for attempt in range(1, 4):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        try:
            with opener.open(req, timeout=60) as resp:
                final_url = resp.geturl()
                if not final_url.startswith("https://"):
                    raise SetupTmuxError(
                        f"download redirected to non-HTTPS URL: {final_url}"
                    )
                digest = hashlib.sha256()
                with destination.open("wb") as fh:
                    while True:
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        fh.write(chunk)
                        digest.update(chunk)
            actual = digest.hexdigest()
            if actual != expected:
                destination.unlink(missing_ok=True)
                raise SetupTmuxError(
                    f"SHA-256 mismatch for {url}: expected {expected}, got {actual}"
                )
            return
        except SetupTmuxError:
            raise
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            destination.unlink(missing_ok=True)
            last_err = exc
            if attempt < 3:
                time.sleep(attempt)
                continue
            raise SetupTmuxError(f"download failed for {url}: {exc}") from exc

    raise SetupTmuxError(f"download failed for {url}: {last_err}")


def safe_extract_tar_gz(archive: pathlib.Path, dest: pathlib.Path) -> None:
    """Safely extract a `.tar.gz` archive rejecting symlinks and traversal."""
    dest_resolved = dest.resolve()
    dest_resolved.mkdir(parents=True, exist_ok=True)

    with tarfile.open(archive, mode="r:gz") as tf:
        members = tf.getmembers()
        for member in members:
            name = member.name
            if not name or "\x00" in name:
                raise SetupTmuxError(f"unsafe tar entry name: {name!r}")
            if member.issym() or member.islnk():
                raise SetupTmuxError(f"refusing symlink/hardlink in archive: {name!r}")
            if not (member.isfile() or member.isdir()):
                raise SetupTmuxError(f"refusing special file in archive: {name!r}")
            rel_path = pathlib.PurePosixPath(name)
            if rel_path.is_absolute() or ".." in rel_path.parts:
                raise SetupTmuxError(f"refusing path traversal in archive: {name!r}")
            target = (dest_resolved / pathlib.Path(*rel_path.parts)).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise SetupTmuxError(
                    f"archive entry escapes target directory: {name!r}"
                )

        for member in members:
            rel_path = pathlib.PurePosixPath(member.name)
            target = (dest_resolved / pathlib.Path(*rel_path.parts)).resolve()
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
            elif member.isfile():
                target.parent.mkdir(parents=True, exist_ok=True)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise SetupTmuxError(
                        f"unable to read archive entry: {member.name!r}"
                    )
                with extracted, target.open("wb") as out_fh:
                    shutil.copyfileobj(extracted, out_fh, length=65536)
                mode = 0o755 if (member.mode & 0o111) else 0o644
                os.chmod(target, mode)
                if member.mtime and member.mtime > 0:
                    os.utime(target, (member.mtime, member.mtime))


def _find_prebuilt_asset(
    release: Any, target: str, release_ver: str | None
) -> tuple[str | None, str | None]:
    if not isinstance(release, dict):
        return None, None
    assets = release.get("assets")
    if not isinstance(assets, list):
        return None, None
    suffix = f"-{target}.tar.gz"
    exact = f"tmux-{release_ver}{suffix}" if release_ver else None
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        name = asset.get("name")
        url = asset.get("browser_download_url")
        if not isinstance(name, str) or not isinstance(url, str):
            continue
        if not url.startswith("https://"):
            continue
        matched = (
            name == exact
            if exact is not None
            else (
                name.startswith("tmux-")
                and name.endswith(suffix)
                and len(name) > len("tmux-") + len(suffix)
            )
        )
        if matched:
            sha = normalize_sha256(asset.get("digest"))
            return url, sha
    return None, None


def _find_tarball_asset(release: Any, version: str) -> tuple[str | None, str | None]:
    if not isinstance(release, dict):
        return None, None
    assets = release.get("assets")
    if not isinstance(assets, list):
        return None, None
    expected = f"tmux-{version}.tar.gz"
    for asset in assets:
        if not isinstance(asset, dict):
            continue
        url = asset.get("browser_download_url")
        if (
            asset.get("name") == expected
            and isinstance(url, str)
            and url.startswith("https://")
        ):
            sha = normalize_sha256(asset.get("digest"))
            return url, sha
    return None, None


def resolve_latest_release(manifest: Mapping[str, Any], fetcher: JsonFetcher) -> str:
    """Resolve `latest` to the newest stable tmux release (never `preview`)."""
    releases = manifest["releases"]
    best = releases[0]["version"]
    for item in releases[1:]:
        if compare_versions(item["version"], best) > 0:
            best = item["version"]

    upstream = fetcher(TMUX_RELEASES_API, True)
    if isinstance(upstream, list):
        for rel in upstream:
            if not isinstance(rel, dict):
                continue
            if rel.get("draft") or rel.get("prerelease"):
                continue
            tag = rel.get("tag_name")
            if (
                isinstance(tag, str)
                and is_release_version(tag)
                and compare_versions(tag, best) > 0
            ):
                best = tag
    return best


def clean_git_env(extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Return a copy of os.environ without ambient GIT_* overrides."""
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_STRIP}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if extra:
        env.update(extra)
    return env


def ref_candidates(ref: str, ref_kind: str | None) -> list[str]:
    """Return ordered git refspec candidates for a ref and kind."""
    if ref_kind == "branch":
        return [f"refs/heads/{ref}"]
    if ref_kind == "tag":
        return [f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}"]
    if ref.startswith("refs/"):
        return [f"{ref}^{{}}", ref]
    return [f"refs/tags/{ref}^{{}}", f"refs/tags/{ref}", f"refs/heads/{ref}"]


def resolve_git_commit(repo: str, ref: str, ref_kind: str | None) -> str:
    """Resolve a git ref to a 40-hex commit SHA via `git ls-remote`."""
    validate_repo(repo)
    validate_ref(ref)
    if _COMMIT_RE.fullmatch(ref.lower()):
        return ref.lower()
    if ref_kind == "rev":
        raise SetupTmuxError(
            f"git rev {ref!r} must be a full 40-hex commit SHA "
            "(use branch:, tag:, or ref: for named refs)"
        )

    names = ref_candidates(ref, ref_kind)
    proc = subprocess.run(
        [
            "git",
            "-c",
            "protocol.ext.allow=never",
            "ls-remote",
            "--",
            repo,
            *names,
        ],
        check=False,
        capture_output=True,
        text=True,
        env=clean_git_env(),
    )
    if proc.returncode != 0:
        raise SetupTmuxError(
            f"git ls-remote failed for {repo} ({ref}): {proc.stderr.strip()}"
        )

    found: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        commit, sep, name = line.partition("\t")
        if sep and _COMMIT_RE.fullmatch(commit.lower()):
            found[name.strip()] = commit.lower()

    for name in names:
        if name in found:
            return found[name]
    raise SetupTmuxError(f"{repo} has no ref matching {ref!r}")


def build_cache_key(
    *,
    mode: str,
    os_name: str,
    cache_arch: str,
    version_or_slug: str,
    source: str,
    os_abi: str,
    configure_args: Sequence[str],
    patch_hashes: Sequence[str],
    bundle_libevent: bool,
    recipe_version: str,
    libevent_sha256: str | None = None,
    custom_prefix: str | None = None,
) -> str:
    """Compute the two-tier immutable cache key."""
    if mode == "prebuilt":
        base_key = (
            f"tmux-prebuilt-v1-{os_name}-{cache_arch}-"
            f"{slugify(version_or_slug)}-{source[:16]}"
        )
    else:
        payload = {
            "source": source,
            "os_abi": os_abi,
            "arch": cache_arch,
            "configure_args": list(configure_args),
            "patch_hashes": list(patch_hashes),
            "bundle_libevent": bundle_libevent,
            "libevent_sha256": libevent_sha256 if bundle_libevent else None,
            "recipe_version": recipe_version,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
        digest16 = hashlib.sha256(encoded).hexdigest()[:16]
        base_key = (
            f"tmux-source-v1-{os_name}-{cache_arch}-"
            f"{slugify(os_abi)}-{slugify(version_or_slug)}-{digest16}"
        )

    if custom_prefix:
        prefix_hash = hashlib.sha256(custom_prefix.encode("utf-8")).hexdigest()[:8]
        return f"{base_key}-p{prefix_hash}"
    return base_key


def resolve_install_plan(
    *,
    version: str = "",
    version_file: str = "",
    prefix: str = "",
    compile_source: bool = False,
    configure_args_raw: str = "",
    patches_raw: str = "",
    repo: str = TMUX_REPO,
    bundle_libevent: str = "auto",
    install_dependencies: bool = True,
    skip_smoke_test: bool = False,
    manifest: Mapping[str, Any] | None = None,
    fetcher: JsonFetcher | None = None,
    git_resolver: Callable[[str, str, str | None], str] | None = None,
    os_override: str | None = None,
    arch_override: str | None = None,
    os_abi: str | None = None,
    recipe_version: str | None = None,
    runner_temp: pathlib.Path | None = None,
    base_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Resolve all inputs into a deterministic, validated installation plan."""
    manifest_data = manifest if manifest is not None else load_manifest()
    fetch = fetcher if fetcher is not None else fetch_github_json
    resolve_commit = git_resolver if git_resolver is not None else resolve_git_commit

    os_name, cache_arch, target = detect_platform(os_override, arch_override)
    bundle_mode = parse_bundle_libevent(bundle_libevent)
    configure_args = parse_and_validate_configure_args(configure_args_raw)
    patches = parse_and_validate_patches(patches_raw, base_dir=base_dir)

    repo_clean = repo.strip() if repo else TMUX_REPO
    if not repo_clean:
        repo_clean = TMUX_REPO
    validate_repo(repo_clean)
    is_custom_repo = repo_clean != TMUX_REPO

    prefix_clean = prefix.strip()
    if "\x00" in prefix_clean or "\r" in prefix_clean or "\n" in prefix_clean:
        raise SetupTmuxError("prefix must not contain NUL or newline characters")

    ver_clean = version.strip()
    vf_clean = version_file.strip()
    if ver_clean and vf_clean:
        raise SetupTmuxError("cannot specify both 'version' and 'version-file'")
    if vf_clean:
        vf_path = pathlib.Path(vf_clean).expanduser()
        if not vf_path.is_absolute():
            root = base_dir if base_dir is not None else pathlib.Path.cwd()
            vf_path = root / vf_path
        raw_version = parse_version_file(vf_path)
    elif ver_clean:
        raw_version = ver_clean
    else:
        raw_version = "latest"

    ref_kind, parsed_ref = parse_ref(raw_version)
    is_git_request = parsed_ref is not None or is_custom_repo

    needs_source = (
        compile_source
        or bundle_mode == "true"
        or bool(patches)
        or bool(configure_args)
        or is_git_request
    )

    pinned_by_ver: dict[str, dict[str, Any]] = {
        item["version"]: item for item in manifest_data["releases"]
    }

    mode: str
    source_kind: str
    source: str
    url: str | None = None
    release: str | None = None
    git_ref: str | None = None
    git_ref_kind: str | None = None
    key_label: str

    if is_git_request:
        git_ref = parsed_ref if parsed_ref is not None else validate_ref(raw_version)
        git_ref_kind = ref_kind or "ref"
        source = resolve_commit(repo_clean, git_ref, git_ref_kind)
        mode = "source"
        source_kind = "git"
        key_label = git_ref
    elif raw_version == "preview":
        if needs_source:
            raise SetupTmuxError(
                "cannot compile 'preview' from a release tarball: "
                "use branch:master or ref:master instead"
            )
        rel = fetch(TMUX_PREVIEW_API, False)
        asset_url, asset_sha = _find_prebuilt_asset(rel, target, None)
        if not asset_url:
            raise SetupTmuxError(
                f"no tmux preview build found for platform {target!r} "
                "(use branch:master to build from git instead)"
            )
        source = require_sha256(
            asset_sha,
            f"tmux preview ({target})",
            "use branch:master to build from git instead",
        )
        url = asset_url
        mode = "prebuilt"
        source_kind = "prebuilt"
        key_label = "preview"
    else:
        resolved_ver = (
            resolve_latest_release(manifest_data, fetch)
            if raw_version == "latest"
            else raw_version
        )
        if not is_release_version(resolved_ver):
            try:
                bare_ref = validate_ref(resolved_ver)
                source = resolve_commit(repo_clean, bare_ref, "ref")
            except SetupTmuxError as exc:
                raise SetupTmuxError(
                    f"unknown tmux version {raw_version!r} ({exc}): use a tmux release "
                    "(such as 3.8), latest, preview, or a git ref "
                    "(rev:<sha>, tag:<tag>, branch:<name>, ref:<ref>)"
                ) from exc
            git_ref = bare_ref
            git_ref_kind = "ref"
            mode = "source"
            source_kind = "git"
            key_label = bare_ref
        else:
            release = resolved_ver
            key_label = resolved_ver
            pinned = pinned_by_ver.get(resolved_ver)

            if not needs_source and pinned and isinstance(pinned.get("prebuilt"), dict):
                pre_sha = pinned["prebuilt"].get(target)
                if pre_sha:
                    mode = "prebuilt"
                    source_kind = "prebuilt"
                    url = (
                        f"{TMUX_BUILDS_BASE}/v{resolved_ver}/"
                        f"tmux-{resolved_ver}-{target}.tar.gz"
                    )
                    source = require_sha256(
                        pre_sha,
                        f"tmux {resolved_ver} ({target})",
                        "check releases.json",
                    )
                else:
                    mode = "source"
                    source_kind = "tarball"
                    url = (
                        f"{TMUX_TARBALL_BASE}/{resolved_ver}/tmux-{resolved_ver}.tar.gz"
                    )
                    source = require_sha256(
                        pinned["tarball_sha256"],
                        f"tmux-{resolved_ver}.tar.gz",
                        "check releases.json",
                    )
            elif pinned:
                mode = "source"
                source_kind = "tarball"
                url = f"{TMUX_TARBALL_BASE}/{resolved_ver}/tmux-{resolved_ver}.tar.gz"
                source = require_sha256(
                    pinned["tarball_sha256"],
                    f"tmux-{resolved_ver}.tar.gz",
                    "check releases.json",
                )
            else:
                prebuilt_url: str | None = None
                prebuilt_sha: str | None = None
                if not needs_source:
                    pre_rel = fetch(
                        f"https://api.github.com/repos/tmux/tmux-builds/releases/tags/v{resolved_ver}",
                        True,
                    )
                    prebuilt_url, prebuilt_sha = _find_prebuilt_asset(
                        pre_rel, target, resolved_ver
                    )
                if prebuilt_url and prebuilt_sha:
                    mode = "prebuilt"
                    source_kind = "prebuilt"
                    url = prebuilt_url
                    source = prebuilt_sha
                else:
                    src_rel = fetch(
                        f"https://api.github.com/repos/tmux/tmux/releases/tags/{resolved_ver}",
                        False,
                    )
                    tar_url, tar_sha = _find_tarball_asset(src_rel, resolved_ver)
                    if not tar_url:
                        raise SetupTmuxError(
                            f"release tarball tmux-{resolved_ver}.tar.gz not found on tmux/tmux"
                        )
                    source = require_sha256(
                        tar_sha,
                        f"tmux-{resolved_ver}.tar.gz",
                        f"use tag:{resolved_ver} to build from git instead",
                    )
                    mode = "source"
                    source_kind = "tarball"
                    url = tar_url

    should_bundle_libevent = mode == "source" and bundle_mode in ("auto", "true")
    eff_os_abi = os_abi if os_abi is not None else detect_os_abi(os_name)
    eff_recipe_version = (
        recipe_version if recipe_version is not None else BUILD_RECIPE_VERSION
    )
    patch_hashes = [p["sha256"] for p in patches]
    libevent_sha256 = (
        str(manifest_data["libevent"]["sha256"]) if should_bundle_libevent else None
    )

    temp_root = (
        runner_temp
        if runner_temp is not None
        else pathlib.Path(
            os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
        ).resolve()
    )
    custom_prefix_str = (
        str(pathlib.Path(prefix_clean).expanduser().resolve()) if prefix_clean else None
    )

    cache_key = build_cache_key(
        mode=mode,
        os_name=os_name,
        cache_arch=cache_arch,
        version_or_slug=key_label,
        source=source,
        os_abi=eff_os_abi,
        configure_args=configure_args,
        patch_hashes=patch_hashes,
        bundle_libevent=should_bundle_libevent,
        recipe_version=eff_recipe_version,
        libevent_sha256=libevent_sha256,
        custom_prefix=custom_prefix_str,
    )

    if custom_prefix_str is not None:
        resolved_prefix = pathlib.Path(custom_prefix_str)
    else:
        resolved_prefix = temp_root / "setup-tmux" / cache_key

    return {
        "schema_version": 1,
        "requested_version": raw_version,
        "release": release,
        "mode": mode,
        "source_kind": source_kind,
        "source": source,
        "url": url,
        "repo": repo_clean if source_kind == "git" else None,
        "git_ref": git_ref,
        "git_ref_kind": git_ref_kind,
        "os": os_name,
        "os_abi": eff_os_abi,
        "arch": cache_arch,
        "target": target,
        "prefix": str(resolved_prefix),
        "cache_key": cache_key,
        "configure_args": configure_args,
        "patches": patches,
        "bundle_libevent": should_bundle_libevent,
        "install_dependencies": install_dependencies,
        "needs_deps": mode == "source" and install_dependencies,
        "skip_smoke_test": skip_smoke_test,
        "libevent": manifest_data["libevent"] if should_bundle_libevent else None,
    }


def reported_version(binary: pathlib.Path) -> str:
    """Run `tmux -V` and return the version without the `tmux ` prefix."""
    proc = subprocess.run(
        [str(binary), "-V"],
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    )
    out = proc.stdout.strip()
    if not out.startswith("tmux "):
        raise SetupTmuxError(f"unexpected output from '{binary} -V': {out!r}")
    return out.removeprefix("tmux ")


def _usable_tmp_root(candidate: str | None) -> str | None:
    if not candidate or not candidate.startswith("/"):
        return None
    if any(ch.isspace() or ch == ":" for ch in candidate):
        return None
    cleaned = candidate.rstrip("/")
    return cleaned or None


def make_space_free_temp_dir(prefix: str) -> pathlib.Path:
    """Create a space-free temporary directory for autotools builds."""
    tmp_root = _usable_tmp_root(os.environ.get("TMPDIR")) or "/tmp"
    return pathlib.Path(tempfile.mkdtemp(prefix=f"{prefix}.", dir=tmp_root))


def make_short_socket_dir() -> pathlib.Path:
    """Create a short temp directory well below macOS's 104-byte sun_path limit."""
    tmp_root = _usable_tmp_root(os.environ.get("TMPDIR"))
    base = tmp_root if (tmp_root and len(tmp_root) <= 60) else "/tmp"
    return pathlib.Path(tempfile.mkdtemp(prefix="st.", dir=base))


def probe_binary(binary: pathlib.Path, plan: Mapping[str, Any]) -> str:
    """Verify binary is a regular executable, passes `tmux -V` and daemon probe."""
    if not binary.exists() or binary.is_symlink() or not binary.is_file():
        raise SetupTmuxError(
            f"installed tmux binary is missing or is a symlink: {binary}"
        )
    if not os.access(binary, os.X_OK):
        raise SetupTmuxError(f"installed tmux binary is not executable: {binary}")

    reported = reported_version(binary)
    release = plan.get("release")
    patches = plan.get("patches") or []
    if (
        release
        and not patches
        and plan.get("source_kind") in ("prebuilt", "tarball")
        and reported != release
    ):
        raise SetupTmuxError(
            f"installed tmux reported {reported!r}, expected {release!r}"
        )

    if plan.get("skip_smoke_test"):
        return reported

    probe_dir = make_short_socket_dir()
    sock = probe_dir / "s"
    env = {k: v for k, v in os.environ.items() if k not in ("TMUX", "TMUX_PANE")}
    env["SHELL"] = "/bin/sh"
    base_cmd = [str(binary), "-f", "/dev/null", "-S", str(sock)]

    try:
        # Two argv tokens (`sleep`, `10`) let tmux execvp without invoking $SHELL.
        subprocess.run(
            [*base_cmd, "new-session", "-d", "-s", "probe", "sleep", "10"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        disp = subprocess.run(
            [*base_cmd, "display-message", "-p", "#{version}"],
            check=True,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )
        connected = disp.stdout.strip()
        if not connected:
            raise SetupTmuxError("tmux daemon smoke test returned empty version")
        if not patches and connected != reported:
            raise SetupTmuxError(
                f"tmux daemon version {connected!r} differs from -V {reported!r}"
            )
    except SetupTmuxError:
        raise
    except (OSError, subprocess.SubprocessError) as exc:
        stderr = ""
        if isinstance(exc, subprocess.CalledProcessError) and exc.stderr:
            stderr = f": {exc.stderr.strip()}"
        raise SetupTmuxError(
            "tmux daemon smoke test failed "
            f"(set skip-smoke-test=true in restricted sandboxes){stderr}"
        ) from exc
    finally:
        try:
            if sock.exists():
                subprocess.run(
                    [*base_cmd, "kill-server"],
                    check=False,
                    capture_output=True,
                    env=env,
                    timeout=5,
                )
        finally:
            shutil.rmtree(probe_dir, ignore_errors=True)

    return reported


def write_build_metadata(
    prefix: pathlib.Path,
    plan: Mapping[str, Any],
    reported: str,
    binary: pathlib.Path,
) -> None:
    """Write build.json recording immutable cache identity and binary SHA-256."""
    record = {
        "schema_version": 1,
        "cache_key": plan["cache_key"],
        "mode": plan["mode"],
        "source": plan["source"],
        "version": reported,
        "binary_sha256": sha256_file(binary),
    }
    (prefix / "build.json").write_text(
        json.dumps(record, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


def validate_cached_install(
    prefix: pathlib.Path, plan: Mapping[str, Any]
) -> tuple[bool, str | None, str]:
    """Validate an existing prefix against build.json, SHA-256, and smoke probe."""
    binary = prefix / "bin" / "tmux"
    meta_path = prefix / "build.json"

    try:
        if (
            not prefix.exists()
            or prefix.is_symlink()
            or not prefix.is_dir()
            or binary.parent.is_symlink()
            or not binary.parent.is_dir()
            or binary.is_symlink()
            or not binary.is_file()
            or not os.access(binary, os.X_OK)
            or meta_path.is_symlink()
            or not meta_path.is_file()
        ):
            return False, None, "missing binary or build.json"

        record = json.loads(meta_path.read_text(encoding="utf-8"))
        if not isinstance(record, dict):
            return False, None, "build.json is not a JSON object"
        if record.get("schema_version") != 1:
            return False, None, "unsupported build.json schema_version"
        if record.get("cache_key") != plan["cache_key"]:
            return False, None, "cache_key mismatch in build.json"
        if record.get("mode") != plan["mode"]:
            return False, None, "mode mismatch in build.json"
        if record.get("source") != plan["source"]:
            return False, None, "source mismatch in build.json"
        actual_sha = sha256_file(binary)
        if record.get("binary_sha256") != actual_sha:
            return False, None, "binary SHA-256 mismatch"

        reported = probe_binary(binary, plan)
    except (OSError, ValueError, SetupTmuxError, subprocess.SubprocessError) as exc:
        return False, None, str(exc)

    return True, reported, ""


def remove_path(path: pathlib.Path) -> None:
    """Safely remove a file, symlink, or directory tree if present."""
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def rotate_mirrors(mirrors: str) -> str:
    """Move the first mirror line to the end so retries try another mirror."""
    lines = mirrors.splitlines()
    return "".join(f"{line}\n" for line in [*lines[1:], *lines[:1]])


def privileged_cmd(command: Sequence[str], *, root: bool | None = None) -> list[str]:
    """Prefix command with sudo unless already running as root."""
    is_root = (os.geteuid() == 0) if root is None else root
    return list(command) if is_root else ["sudo", *command]


def run_apt_with_retries(
    args: Sequence[str],
    *,
    timeout: int = APT_TIMEOUT,
    attempts: int = APT_ATTEMPTS,
    mirrors: pathlib.Path = APT_MIRRORS,
    root: bool | None = None,
    execute: Callable[..., int] | None = None,
) -> None:
    """Run apt-get under timeout with mirror rotation across retries."""

    def _default_exec(cmd: Sequence[str], *, stdin: str | None = None) -> int:
        return subprocess.run(
            cmd,
            input=stdin,
            text=True,
            check=False,
            stdout=None if stdin is None else subprocess.DEVNULL,
        ).returncode

    runner = execute if execute is not None else _default_exec
    apt_cmd = privileged_cmd(
        [
            "env",
            "DEBIAN_FRONTEND=noninteractive",
            "NEEDRESTART_MODE=l",
            "NEEDRESTART_SUSPEND=1",
            "timeout",
            f"--kill-after={APT_KILL_AFTER}",
            str(timeout),
            "apt-get",
            "-o",
            "Acquire::Retries=3",
            *args,
        ],
        root=root,
    )

    for attempt in range(1, attempts + 1):
        if runner(apt_cmd) == 0:
            return
        print(f"apt-get: attempt {attempt} of {attempts} failed", file=sys.stderr)
        if attempt < attempts and mirrors.is_file() and mirrors.stat().st_size > 0:
            rotated = rotate_mirrors(mirrors.read_text(encoding="utf-8"))
            runner(privileged_cmd(["tee", str(mirrors)], root=root), stdin=rotated)

    raise SetupTmuxError(f"apt-get failed after {attempts} attempts: {' '.join(args)}")


def _dpkg_installed(package: str) -> bool:
    if shutil.which("dpkg-query") is None:
        return False
    proc = subprocess.run(
        ["dpkg-query", "-W", "-f=${Status}\n", package],
        check=False,
        capture_output=True,
        text=True,
    )
    return proc.returncode == 0 and "install ok installed" in proc.stdout


def _pkg_config_exists(pkg: str, *, env: Mapping[str, str] | None = None) -> bool:
    if shutil.which("pkg-config") is None:
        return False
    return (
        subprocess.run(
            ["pkg-config", "--exists", pkg],
            check=False,
            capture_output=True,
            env=env,
        ).returncode
        == 0
    )


def _has_system_libevent(os_name: str, arch: str) -> bool:
    for pkg in ("libevent_core >= 2", "libevent >= 2"):
        if _pkg_config_exists(pkg):
            return True
    if os_name == "macos":
        brew_prefix = "/opt/homebrew" if arch == "arm64" else "/usr/local"
        pc_dir = pathlib.Path(brew_prefix) / "opt" / "libevent" / "lib" / "pkgconfig"
        if (pc_dir / "libevent_core.pc").is_file() or (
            pc_dir / "libevent.pc"
        ).is_file():
            env = dict(os.environ)
            env["PKG_CONFIG_PATH"] = _prepend_env(
                os.environ.get("PKG_CONFIG_PATH"), str(pc_dir), ":"
            )
            for pkg in ("libevent_core >= 2", "libevent >= 2"):
                if _pkg_config_exists(pkg, env=env):
                    return True
    return False


def _plan_needs_autotools(plan: Mapping[str, Any]) -> bool:
    return plan.get("source_kind") == "git" or bool(plan.get("patches"))


def missing_linux_packages(
    plan: Mapping[str, Any],
    *,
    which: Callable[[str], str | None] = shutil.which,
    dpkg_installed: Callable[[str], bool] = _dpkg_installed,
    pkg_config_exists: Callable[[str], bool] = _pkg_config_exists,
    has_libevent: Callable[[], bool] | None = None,
    has_libc_headers: Callable[[], bool] | None = None,
) -> list[str]:
    """Return only the apt packages actually missing for this source build."""
    missing: list[str] = []
    has_cc = any(which(cmd) is not None for cmd in ("cc", "gcc", "clang"))
    has_make = which("make") is not None
    libc_ok = (
        has_libc_headers()
        if has_libc_headers is not None
        else (
            pathlib.Path("/usr/include/stdio.h").is_file()
            or dpkg_installed("libc6-dev")
        )
    )
    if not (has_cc and has_make and libc_ok):
        missing.append("build-essential")

    if not any(which(cmd) is not None for cmd in ("bison", "yacc", "byacc")):
        missing.append("bison")

    has_pkg_config = which("pkg-config") is not None
    if not has_pkg_config:
        missing.append("pkg-config")

    ncurses_ok = (
        has_pkg_config
        and (pkg_config_exists("ncursesw") or pkg_config_exists("ncurses"))
    ) or dpkg_installed("libncurses-dev")
    if not ncurses_ok:
        missing.append("libncurses-dev")

    if _plan_needs_autotools(plan):
        if which("autoconf") is None:
            missing.append("autoconf")
        if which("automake") is None or which("aclocal") is None:
            missing.append("automake")

    if not bool(plan["bundle_libevent"]):
        libevent_ok = (
            has_libevent()
            if has_libevent is not None
            else _has_system_libevent("linux", plan["arch"])
        )
        if not libevent_ok:
            missing.append("libevent-dev")

    return missing


def missing_macos_formulae(
    plan: Mapping[str, Any],
    *,
    which: Callable[[str], str | None] = shutil.which,
    has_libevent: Callable[[], bool] | None = None,
) -> list[str]:
    """Return only the Homebrew formulae actually missing for this source build."""
    formulae: list[str] = []
    if which("pkg-config") is None:
        formulae.append("pkg-config")
    if _plan_needs_autotools(plan):
        if which("autoconf") is None:
            formulae.append("autoconf")
        if which("automake") is None or which("aclocal") is None:
            formulae.append("automake")
    if not bool(plan["bundle_libevent"]):
        libevent_ok = (
            has_libevent()
            if has_libevent is not None
            else _has_system_libevent("macos", plan["arch"])
        )
        if not libevent_ok:
            formulae.append("libevent")
    return formulae


def install_os_dependencies(plan: Mapping[str, Any]) -> None:
    """Install missing OS build packages for a source build."""
    os_name = plan["os"]

    if os_name == "linux":
        missing = missing_linux_packages(plan)
        if not missing:
            print("All required Linux build tools are already installed.", flush=True)
            return
        print(f"Installing apt packages: {' '.join(missing)}", flush=True)
        run_apt_with_retries(["update"])
        run_apt_with_retries(["install", "-y", "--no-install-recommends", *missing])
        return

    if os_name == "macos":
        brew_pkgs = missing_macos_formulae(plan)
        if not brew_pkgs:
            print("All required macOS build tools are already installed.", flush=True)
            return
        if shutil.which("brew") is None:
            raise SetupTmuxError(
                f"Homebrew is required to install missing packages: {', '.join(brew_pkgs)}"
            )
        print(f"Installing Homebrew packages: {' '.join(brew_pkgs)}", flush=True)
        env = dict(os.environ)
        env["HOMEBREW_NO_AUTO_UPDATE"] = "1"
        env["HOMEBREW_NO_INSTALL_CLEANUP"] = "1"
        subprocess.run(["brew", "install", *brew_pkgs], check=True, env=env)
        return

    raise SetupTmuxError(f"unsupported OS for install-deps: {os_name!r}")


def _prepend_env(existing: str | None, prefix: str, sep: str) -> str:
    if existing:
        return f"{prefix}{sep}{existing}"
    return prefix


def _append_env(existing: str | None, suffix: str, sep: str) -> str:
    if existing:
        return f"{existing}{sep}{suffix}"
    return suffix


def _cpu_jobs() -> int:
    if hasattr(os, "sched_getaffinity"):
        try:
            return max(1, len(os.sched_getaffinity(0)))
        except OSError:
            pass
    return max(1, os.cpu_count() or 2)


def _require_commands(specs: Sequence[tuple[Sequence[str], str]], reason: str) -> None:
    missing: list[str] = []
    for names, label in specs:
        if not any(shutil.which(name) is not None for name in names):
            missing.append(label)
    if missing:
        raise SetupTmuxError(
            f"missing required build tool(s) for {reason}: {', '.join(missing)}"
        )


def darwin_configure_flags(
    configure_args: Sequence[str],
    configure_text: str,
    has_utf8proc: bool,
    has_jemalloc: bool,
) -> list[str]:
    """Compute Darwin-specific ./configure flags for utf8proc and jemalloc.

    Ported from mise-tmux/lib/build.lua: on macOS, tmux >= 3.3 aborts
    ./configure unless utf8proc (and on >= 3.7c, jemalloc) is explicitly
    enabled or disabled when headers are absent.
    """
    has_utf8_arg = False
    has_jem_arg = False
    has_asan = False
    for arg in configure_args:
        if re.match(r"^--?(?:enable|disable)-utf8proc", arg):
            has_utf8_arg = True
        elif re.match(r"^--?(?:enable|disable)-jemalloc", arg):
            has_jem_arg = True
        elif re.match(r"^--?enable-asan(?:=yes)?$", arg):
            has_asan = True

    flags: list[str] = []
    needs_utf8_choice = (
        "LIBUTF8PROC" in configure_text
        or "must give --enable-utf8proc" in configure_text
    )
    if not has_utf8_arg and needs_utf8_choice and "enable-utf8proc" in configure_text:
        flags.append("--enable-utf8proc" if has_utf8proc else "--disable-utf8proc")
    if not has_jem_arg and "enable-jemalloc" in configure_text:
        use_jemalloc = has_jemalloc and not has_asan
        flags.append("--enable-jemalloc" if use_jemalloc else "--disable-jemalloc")
    return flags


def _darwin_brew_prefix(arch: str) -> str:
    return "/opt/homebrew" if arch == "arm64" else "/usr/local"


def _darwin_probe_pkg(
    build_env: dict[str, str], arch: str, pkg_name: str, brew_pkg: str
) -> bool:
    if (
        subprocess.run(
            ["pkg-config", "--exists", pkg_name],
            check=False,
            capture_output=True,
            env=build_env,
        ).returncode
        == 0
    ):
        return True
    pc_dir = (
        pathlib.Path(_darwin_brew_prefix(arch)) / "opt" / brew_pkg / "lib" / "pkgconfig"
    )
    if (pc_dir / f"{pkg_name}.pc").is_file():
        next_path = _append_env(build_env.get("PKG_CONFIG_PATH"), str(pc_dir), ":")
        probe_env = dict(build_env, PKG_CONFIG_PATH=next_path)
        if (
            subprocess.run(
                ["pkg-config", "--exists", pkg_name],
                check=False,
                capture_output=True,
                env=probe_env,
            ).returncode
            == 0
        ):
            build_env["PKG_CONFIG_PATH"] = next_path
            return True
    return False


def _patch_touches_autotools(patch_text: str) -> bool:
    for line in patch_text.splitlines():
        if line.startswith(("--- ", "+++ ", "diff ")) and (
            "configure.ac" in line or "Makefile.am" in line
        ):
            return True
    return False


def _apply_patches(
    src_dir: pathlib.Path,
    build_dir: pathlib.Path,
    patches: Sequence[Mapping[str, str]],
) -> bool:
    if not patches:
        return False

    touched_autotools = False
    verified_paths: list[pathlib.Path] = []
    for entry in patches:
        p = pathlib.Path(entry["path"])
        if not p.is_file():
            raise SetupTmuxError(f"patch file not found: {p}")
        actual_sha = sha256_file(p)
        if actual_sha != entry["sha256"]:
            raise SetupTmuxError(f"patch file changed after planning: {p}")
        text = p.read_text(encoding="utf-8", errors="replace")
        if _patch_touches_autotools(text):
            touched_autotools = True
        verified_paths.append(p)

    use_git = shutil.which("git") is not None
    if not use_git and shutil.which("patch") is None:
        raise SetupTmuxError("missing required tool for applying patches: git or patch")

    git_env = clean_git_env({"GIT_CEILING_DIRECTORIES": str(build_dir)})
    for p in verified_paths:
        if use_git:
            check = subprocess.run(
                ["git", "apply", "--check", "--", str(p)],
                cwd=src_dir,
                env=git_env,
                capture_output=True,
                text=True,
                check=False,
            )
            if check.returncode != 0:
                raise SetupTmuxError(
                    f"patch failed check ({p}): {check.stderr.strip()}"
                )
            subprocess.run(
                ["git", "apply", "--", str(p)],
                cwd=src_dir,
                env=git_env,
                check=True,
            )
        else:
            res = subprocess.run(
                ["patch", "-p1", "-N", "-i", str(p)],
                cwd=src_dir,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise SetupTmuxError(
                    f"patch failed ({p}): {(res.stderr or res.stdout).strip()}"
                )

    return touched_autotools


def _stage_git_source(plan: Mapping[str, Any], src_dir: pathlib.Path) -> None:
    _require_commands([(["git"], "git")], "git builds")
    src_dir.mkdir(parents=True, exist_ok=True)
    repo = plan["repo"]
    commit = plan["source"]
    git_ref = plan.get("git_ref")
    git_ref_kind = plan.get("git_ref_kind")
    if not repo or not commit:
        raise SetupTmuxError("git build plan is missing repo or commit")

    env = clean_git_env()
    git_base = [
        "git",
        "-c",
        "protocol.ext.allow=never",
        "-c",
        "core.autocrlf=false",
    ]
    subprocess.run(["git", "init", "-q"], cwd=src_dir, env=env, check=True)
    subprocess.run(
        [*git_base, "remote", "add", "origin", "--", repo],
        cwd=src_dir,
        env=env,
        check=True,
    )

    fetched = False
    specs: list[str] = [commit]
    if git_ref and git_ref != commit:
        specs.extend(ref_candidates(git_ref, git_ref_kind))
    for spec in specs:
        res = subprocess.run(
            [*git_base, "fetch", "-q", "--depth", "1", "origin", "--", spec],
            cwd=src_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if res.returncode == 0:
            fetched = True
            break

    if fetched:
        co = subprocess.run(
            [*git_base, "checkout", "-q", "--detach", "FETCH_HEAD", "--"],
            cwd=src_dir,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        if co.returncode != 0:
            fetched = False

    if not fetched:
        subprocess.run(
            [*git_base, "fetch", "-q", "--tags", "origin"],
            cwd=src_dir,
            env=env,
            check=True,
        )
        subprocess.run(
            [*git_base, "checkout", "-q", "--detach", commit, "--"],
            cwd=src_dir,
            env=env,
            check=True,
        )

    head = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=src_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if head.lower() != commit.lower():
        raise SetupTmuxError(
            f"checked out commit {head} does not match planned commit {commit}"
        )


def _single_extracted_root(extract_dir: pathlib.Path) -> pathlib.Path:
    children = [p for p in extract_dir.iterdir() if p.name != "__MACOSX"]
    if len(children) == 1 and children[0].is_dir():
        return children[0]
    return extract_dir


def _build_static_libevent(
    build_dir: pathlib.Path,
    libevent: Mapping[str, str],
    jobs: int,
    build_env: dict[str, str],
) -> None:
    print(f"Building static libevent {libevent['version']}...", flush=True)
    archive = build_dir / f"libevent-{libevent['version']}-stable.tar.gz"
    download_https_verified(libevent["url"], archive, libevent["sha256"])

    le_extract = build_dir / "libevent-extract"
    safe_extract_tar_gz(archive, le_extract)
    le_src = _single_extracted_root(le_extract)

    le_prefix = build_dir / "libevent-static"
    le_lib = le_prefix / "lib"
    le_inc = le_prefix / "include"

    subprocess.run(
        [
            "./configure",
            f"--prefix={le_prefix}",
            f"--libdir={le_lib}",
            "--disable-shared",
            "--enable-static",
            "--disable-openssl",
            "--disable-samples",
            "--disable-libevent-regress",
            "--disable-thread-support",
        ],
        cwd=le_src,
        env=build_env,
        check=True,
    )
    subprocess.run(["make", f"-j{jobs}"], cwd=le_src, env=build_env, check=True)
    subprocess.run(["make", "install"], cwd=le_src, env=build_env, check=True)

    lib_core_a = le_lib / "libevent_core.a"
    lib_a = le_lib / "libevent.a"
    if not lib_core_a.is_file() or not lib_a.is_file():
        raise SetupTmuxError(
            f"static libevent build did not produce {lib_core_a} and {lib_a}"
        )

    pc_dir = le_lib / "pkgconfig"
    build_env["PKG_CONFIG_PATH"] = _prepend_env(
        build_env.get("PKG_CONFIG_PATH"), str(pc_dir), ":"
    )
    build_env["CPPFLAGS"] = _prepend_env(build_env.get("CPPFLAGS"), f"-I{le_inc}", " ")
    build_env["LDFLAGS"] = _prepend_env(build_env.get("LDFLAGS"), f"-L{le_lib}", " ")
    build_env["LIBEVENT_CORE_CFLAGS"] = f"-I{le_inc}"
    build_env["LIBEVENT_CORE_LIBS"] = str(lib_core_a)
    build_env["LIBEVENT_CFLAGS"] = f"-I{le_inc}"
    build_env["LIBEVENT_LIBS"] = str(lib_a)


def install_prebuilt(plan: Mapping[str, Any], prefix: pathlib.Path) -> str:
    """Download, verify, safely extract, and smoke-test a prebuilt tmux binary."""
    url = plan.get("url")
    expected_sha = plan.get("source")
    if not url or not expected_sha:
        raise SetupTmuxError("prebuilt plan is missing url or SHA-256")

    with tempfile.TemporaryDirectory(prefix="setup-tmux-pre-") as tmp:
        tmp_path = pathlib.Path(tmp)
        archive = tmp_path / "tmux-prebuilt.tar.gz"
        download_https_verified(url, archive, expected_sha)

        extract_dir = tmp_path / "extract"
        safe_extract_tar_gz(archive, extract_dir)

        candidates = [extract_dir / "bin" / "tmux", extract_dir / "tmux"]
        found: pathlib.Path | None = None
        for cand in candidates:
            if cand.exists():
                if cand.is_symlink() or not cand.is_file():
                    raise SetupTmuxError(
                        f"expected regular file in prebuilt archive, got {cand}"
                    )
                found = cand
                break
        if found is None:
            raise SetupTmuxError(
                "prebuilt archive did not contain 'bin/tmux' or 'tmux'"
            )

        remove_path(prefix)
        bin_dir = prefix / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        dest_bin = bin_dir / "tmux"
        shutil.copyfile(found, dest_bin)
        os.chmod(
            dest_bin,
            stat.S_IRWXU | stat.S_IRGRP | stat.S_IXGRP | stat.S_IROTH | stat.S_IXOTH,
        )

    reported = probe_binary(prefix / "bin" / "tmux", plan)
    write_build_metadata(prefix, plan, reported, prefix / "bin" / "tmux")
    return reported


def install_from_source(plan: Mapping[str, Any], prefix: pathlib.Path) -> str:
    """Build tmux from a verified tarball or resolved git commit and install."""
    _require_commands(
        [
            (["cc", "gcc", "clang"], "a C compiler (cc, gcc, or clang)"),
            (["make"], "make"),
            (["pkg-config"], "pkg-config"),
            (["bison", "yacc", "byacc"], "bison or byacc"),
        ],
        "compiling tmux",
    )

    build_dir = make_space_free_temp_dir("setup-tmux-build")
    try:
        src_kind = plan["source_kind"]
        if src_kind == "tarball":
            archive = build_dir / "tmux-source.tar.gz"
            download_https_verified(plan["url"], archive, plan["source"])
            extract_dir = build_dir / "tar-extract"
            safe_extract_tar_gz(archive, extract_dir)
            src_dir = _single_extracted_root(extract_dir)
        elif src_kind == "git":
            src_dir = build_dir / "src"
            _stage_git_source(plan, src_dir)
        else:
            raise SetupTmuxError(f"unexpected source_kind: {src_kind!r}")

        touched_autotools = _apply_patches(
            src_dir, build_dir, plan.get("patches") or []
        )

        configure_path = src_dir / "configure"
        autogen_path = src_dir / "autogen.sh"
        if not configure_path.is_file() or touched_autotools:
            _require_commands(
                [(["autoconf"], "autoconf"), (["automake"], "automake")],
                "generating configure from source",
            )
            if autogen_path.is_file():
                subprocess.run(["sh", "autogen.sh"], cwd=src_dir, check=True)
            else:
                subprocess.run(["autoreconf", "-fi"], cwd=src_dir, check=True)

        jobs = _cpu_jobs()
        build_env = dict(os.environ)

        if plan["bundle_libevent"]:
            libevent = plan.get("libevent")
            if not isinstance(libevent, dict):
                raise SetupTmuxError("missing libevent manifest entry")
            _build_static_libevent(build_dir, libevent, jobs, build_env)
        elif plan["os"] == "macos":
            pc_dir = (
                pathlib.Path(_darwin_brew_prefix(plan["arch"]))
                / "opt"
                / "libevent"
                / "lib"
                / "pkgconfig"
            )
            if (pc_dir / "libevent_core.pc").is_file() or (
                pc_dir / "libevent.pc"
            ).is_file():
                build_env["PKG_CONFIG_PATH"] = _prepend_env(
                    build_env.get("PKG_CONFIG_PATH"), str(pc_dir), ":"
                )

        # Stage install into a space-free temp prefix because tmux's Makefile
        # leaves $(DESTDIR)$(mandir) unquoted in install-exec-hook.
        stage_prefix = build_dir / "install"
        stage_prefix.mkdir(parents=True, exist_ok=True)

        cfg_cmd = ["./configure", f"--prefix={stage_prefix}"]
        user_configure_args: list[str] = list(plan.get("configure_args") or [])

        if plan["os"] == "macos" and configure_path.is_file():
            cfg_text = configure_path.read_text(encoding="utf-8", errors="replace")
            has_utf8 = _darwin_probe_pkg(
                build_env, plan["arch"], "libutf8proc", "utf8proc"
            )
            has_jem = _darwin_probe_pkg(build_env, plan["arch"], "jemalloc", "jemalloc")
            user_disabled_utf8 = any(
                re.match(r"^--?disable-utf8proc", arg) for arg in user_configure_args
            )
            # tmux < 3.4 checks utf8proc via AC_CHECK_HEADER/AC_SEARCH_LIBS
            # without pkg-config, so append Homebrew flags for Apple Silicon.
            if has_utf8 and not user_disabled_utf8 and "LIBUTF8PROC" not in cfg_text:
                cflags_proc = subprocess.run(
                    ["pkg-config", "--cflags", "libutf8proc"],
                    env=build_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                ldflags_proc = subprocess.run(
                    ["pkg-config", "--libs-only-L", "libutf8proc"],
                    env=build_env,
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if cflags_proc.returncode == 0 and ldflags_proc.returncode == 0:
                    cf = cflags_proc.stdout.strip()
                    lf = ldflags_proc.stdout.strip()
                    if cf:
                        build_env["CPPFLAGS"] = _append_env(
                            build_env.get("CPPFLAGS"), cf, " "
                        )
                    if lf:
                        build_env["LDFLAGS"] = _append_env(
                            build_env.get("LDFLAGS"), lf, " "
                        )
                else:
                    has_utf8 = False
            cfg_cmd.extend(
                darwin_configure_flags(user_configure_args, cfg_text, has_utf8, has_jem)
            )

        cfg_cmd.extend(user_configure_args)

        cfg_proc = subprocess.run(
            cfg_cmd,
            cwd=src_dir,
            env=build_env,
            capture_output=True,
            text=True,
            check=False,
        )
        if cfg_proc.returncode != 0:
            combined = f"{cfg_proc.stdout}\n{cfg_proc.stderr}".strip()
            low = combined.lower()
            hint = ""
            if "curses" in low:
                hint = " (install ncurses development headers)"
            elif "utf8proc" in low:
                hint = " (install utf8proc or pass --disable-utf8proc)"
            elif "jemalloc" in low:
                hint = " (install jemalloc or pass --disable-jemalloc)"
            tail = "\n".join(combined.splitlines()[-30:])
            raise SetupTmuxError(f"tmux ./configure failed{hint}:\n{tail}")

        subprocess.run(["make", f"-j{jobs}"], cwd=src_dir, env=build_env, check=True)
        subprocess.run(["make", "install"], cwd=src_dir, env=build_env, check=True)

        remove_path(prefix)
        prefix.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(stage_prefix, prefix, symlinks=False)
    finally:
        shutil.rmtree(build_dir, ignore_errors=True)

    binary = prefix / "bin" / "tmux"
    reported = probe_binary(binary, plan)
    write_build_metadata(prefix, plan, reported, binary)
    return reported


def write_github_output(
    values: Mapping[str, str], path: pathlib.Path | None = None
) -> None:
    """Append key/value outputs safely to GITHUB_OUTPUT when configured."""
    out_env = os.environ.get("GITHUB_OUTPUT", "")
    target = path if path is not None else (pathlib.Path(out_env) if out_env else None)
    if target is None:
        return
    with target.open("a", encoding="utf-8") as fh:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                delim = f"EOF_{hashlib.sha256(value.encode()).hexdigest()[:16]}"
                fh.write(f"{key}<<{delim}\n{value}\n{delim}\n")
            else:
                fh.write(f"{key}={value}\n")


def append_github_path(bin_dir: pathlib.Path, path: pathlib.Path | None = None) -> None:
    """Append bin_dir to GITHUB_PATH when configured."""
    path_env = os.environ.get("GITHUB_PATH", "")
    target = (
        path if path is not None else (pathlib.Path(path_env) if path_env else None)
    )
    if target is None:
        return
    with target.open("a", encoding="utf-8") as fh:
        fh.write(f"{bin_dir}\n")


def _default_plan_file(plan: Mapping[str, Any]) -> pathlib.Path:
    temp_root = pathlib.Path(
        os.environ.get("RUNNER_TEMP") or tempfile.gettempdir()
    ).resolve()
    plans_dir = temp_root / "setup-tmux-plans"
    plans_dir.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(
        f"{plan['cache_key']}\0{plan['prefix']}".encode()
    ).hexdigest()[:16]
    return plans_dir / f"plan-{digest}.json"


def _cmd_plan(args: argparse.Namespace) -> int:
    cache_enabled = parse_bool(args.cache, "cache", default=True)
    parse_bool(args.add_to_path, "add-to-path", default=True)
    plan = resolve_install_plan(
        version=args.version,
        version_file=args.version_file,
        prefix=args.prefix,
        compile_source=parse_bool(args.compile, "compile", default=False),
        configure_args_raw=args.configure_args,
        patches_raw=args.patches,
        repo=args.repo,
        bundle_libevent=args.bundle_libevent,
        install_dependencies=parse_bool(
            args.install_dependencies, "install-dependencies", default=True
        ),
        skip_smoke_test=parse_bool(
            args.skip_smoke_test, "skip-smoke-test", default=False
        ),
    )
    plan_file = (
        pathlib.Path(args.plan_file).expanduser().resolve()
        if args.plan_file
        else _default_plan_file(plan)
    )
    plan_file.parent.mkdir(parents=True, exist_ok=True)
    plan_file.write_text(
        json.dumps(plan, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    print(
        f"Planned tmux install: version={plan['requested_version']} "
        f"mode={plan['mode']} source={plan['source']} "
        f"cache-key={plan['cache_key']}",
        flush=True,
    )
    write_github_output(
        {
            "prefix": plan["prefix"],
            "mode": plan["mode"],
            "source": plan["source"],
            "cache-key": plan["cache_key"],
            "plan-file": str(plan_file),
            "needs-deps": "true" if plan["needs_deps"] else "false",
            "cache": "true" if cache_enabled else "false",
        }
    )
    return 0


def _load_plan_file(path_str: str) -> dict[str, Any]:
    path = pathlib.Path(path_str).expanduser().resolve()
    if not path.is_file():
        raise SetupTmuxError(f"plan file not found: {path}")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("schema_version") != 1:
        raise SetupTmuxError(f"invalid plan file: {path}")
    return data


def _cmd_validate(args: argparse.Namespace) -> int:
    plan = _load_plan_file(args.plan_file)
    add_to_path = parse_bool(args.add_to_path, "add-to-path", default=True)
    cache_restored = args.cache_hit.strip().lower() == "true"
    prefix = pathlib.Path(plan["prefix"])

    ok, reported, reason = validate_cached_install(prefix, plan)
    if ok and reported is not None:
        binary = prefix / "bin" / "tmux"
        if add_to_path:
            append_github_path(binary.parent)
        cache_hit_out = "true" if cache_restored else "false"
        print(
            f"Validated cached tmux {reported} ({binary}, cache-hit={cache_hit_out})",
            flush=True,
        )
        write_github_output(
            {
                "valid": "true",
                "version": reported,
                "binary": str(binary),
                "prefix": str(prefix),
                "mode": plan["mode"],
                "source": plan["source"],
                "cache-key": plan["cache_key"],
                "cache-hit": cache_hit_out,
            }
        )
        return 0

    if cache_restored:
        print(
            f"::warning::Cached tmux at {prefix} failed validation ({reason}); "
            "removing and reinstalling.",
            flush=True,
        )
    elif prefix.exists() or prefix.is_symlink():
        print(
            f"Removing unvalidated existing prefix {prefix} ({reason}).",
            flush=True,
        )
    remove_path(prefix)
    write_github_output({"valid": "false", "cache-hit": "false"})
    return 0


def _cmd_install_deps(args: argparse.Namespace) -> int:
    plan = _load_plan_file(args.plan_file)
    if plan["mode"] != "source" or not plan.get("install_dependencies", True):
        print("Skipping OS dependency installation.", flush=True)
        return 0
    install_os_dependencies(plan)
    return 0


def _cmd_install(args: argparse.Namespace) -> int:
    plan = _load_plan_file(args.plan_file)
    add_to_path = parse_bool(args.add_to_path, "add-to-path", default=True)
    prefix = pathlib.Path(plan["prefix"])

    if plan["mode"] == "prebuilt":
        reported = install_prebuilt(plan, prefix)
    elif plan["mode"] == "source":
        reported = install_from_source(plan, prefix)
    else:
        raise SetupTmuxError(f"unsupported install mode: {plan['mode']!r}")

    binary = prefix / "bin" / "tmux"
    if add_to_path:
        append_github_path(binary.parent)
    print(f"Installed tmux {reported} ({plan['mode']}) at {binary}", flush=True)
    write_github_output(
        {
            "version": reported,
            "binary": str(binary),
            "prefix": str(prefix),
            "mode": plan["mode"],
            "source": plan["source"],
            "cache-key": plan["cache_key"],
            "cache-hit": "false",
        }
    )
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser for setup_tmux.py."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)

    p_plan = sub.add_parser("plan", help="resolve version, mode, prefix, and cache key")
    p_plan.add_argument("--version", default=os.environ.get("INPUT_VERSION", ""))
    p_plan.add_argument(
        "--version-file", default=os.environ.get("INPUT_VERSION_FILE", "")
    )
    p_plan.add_argument("--prefix", default=os.environ.get("INPUT_PREFIX", ""))
    p_plan.add_argument("--compile", default=os.environ.get("INPUT_COMPILE", "false"))
    p_plan.add_argument(
        "--configure-args", default=os.environ.get("INPUT_CONFIGURE_ARGS", "")
    )
    p_plan.add_argument("--patches", default=os.environ.get("INPUT_PATCHES", ""))
    p_plan.add_argument("--repo", default=os.environ.get("INPUT_REPO", TMUX_REPO))
    p_plan.add_argument(
        "--bundle-libevent",
        default=os.environ.get("INPUT_BUNDLE_LIBEVENT", "auto"),
    )
    p_plan.add_argument("--cache", default=os.environ.get("INPUT_CACHE", "true"))
    p_plan.add_argument(
        "--add-to-path", default=os.environ.get("INPUT_ADD_TO_PATH", "true")
    )
    p_plan.add_argument(
        "--install-dependencies",
        default=os.environ.get("INPUT_INSTALL_DEPENDENCIES", "true"),
    )
    p_plan.add_argument(
        "--skip-smoke-test",
        default=os.environ.get("INPUT_SKIP_SMOKE_TEST", "false"),
    )
    p_plan.add_argument("--plan-file", default=os.environ.get("PLAN_FILE", ""))

    p_val = sub.add_parser("validate", help="validate a restored cached tmux install")
    p_val.add_argument(
        "--plan-file",
        default=os.environ.get("PLAN_FILE", ""),
        required=not os.environ.get("PLAN_FILE"),
    )
    p_val.add_argument(
        "--add-to-path", default=os.environ.get("INPUT_ADD_TO_PATH", "true")
    )
    p_val.add_argument("--cache-hit", default=os.environ.get("CACHE_RESTORE_HIT", ""))

    p_deps = sub.add_parser(
        "install-deps", help="install missing OS build dependencies for source builds"
    )
    p_deps.add_argument(
        "--plan-file",
        default=os.environ.get("PLAN_FILE", ""),
        required=not os.environ.get("PLAN_FILE"),
    )

    p_inst = sub.add_parser("install", help="download or compile and validate tmux")
    p_inst.add_argument(
        "--plan-file",
        default=os.environ.get("PLAN_FILE", ""),
        required=not os.environ.get("PLAN_FILE"),
    )
    p_inst.add_argument(
        "--add-to-path", default=os.environ.get("INPUT_ADD_TO_PATH", "true")
    )

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "plan":
            return _cmd_plan(args)
        if args.command == "validate":
            return _cmd_validate(args)
        if args.command == "install-deps":
            return _cmd_install_deps(args)
        if args.command == "install":
            return _cmd_install(args)
    except SetupTmuxError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
