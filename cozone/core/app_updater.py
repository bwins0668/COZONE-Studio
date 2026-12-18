"""Self-update backend for the COZONE desktop application (Windows & macOS).

Fetches the latest GitHub Release for ``bwins0668/COZONE-Studio`` (with an HTML
fallback when the GitHub REST API is rate-limited), selects the matching
platform/architecture/variant asset:
- Windows x64: ``COZONE-Setup-win64-v*.exe``
- macOS Apple Silicon: ``COZONE-macos-arm64-v*.dmg`` / ``COZONE-macos-arm64-lite-v*.dmg``
- macOS Intel: ``COZONE-macos-x86_64-v*.dmg`` / ``COZONE-macos-x86_64-lite-v*.dmg``

Windows hands a verified installer to Inno Setup for an in-place upgrade.
macOS continues to verify and mount the DMG, then copy or hand off the bundle.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import os
import platform
import re
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import weakref
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, BinaryIO, Callable, Iterable

from .. import __version__ as _APP_VERSION
from . import desktop_shortcut as _desktop

log = logging.getLogger("cozone.app_updater")

GITHUB_REPO = "bwins0668/COZONE-Studio"
RELEASES_API_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_WEB_URL = f"https://github.com/{GITHUB_REPO}/releases/latest"
ALLOWED_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)

_MAX_REDIRECTS = 10
_CHUNK_BYTES = 64 * 1024
_SELFCHECK_TIMEOUT_S = 45
_SAFE_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+\-]{0,63}$")
_SAFE_FILENAME_RE = re.compile(r"^[0-9A-Za-z._+\-]{1,180}$")
_WIN_SETUP_RE = re.compile(r"COZONE-Setup-win64-v([0-9]+\.[0-9]+\.[0-9]+)\.exe")
_WIN_SUMS = "SHA256SUMS-win64.txt"
_MAX_SETUP_BYTES = 2 * 1024**3
# Trust only hash values received during this process's release download.
# Never execute a staged file based on a user-writable on-disk receipt.
_verified_setups: dict[str, str] = {}
_setup_lock = threading.Lock()
_drain_hooks_lock = threading.Lock()
_pre_update_drain_hooks: list[Callable[[], Any]] = []
_CONTENT_RANGE_RE = re.compile(r"^\s*bytes\s+(\d+)-(\d+)/(\d+|\*)\s*$", re.IGNORECASE)


def register_pre_update_drain_hook(fn: Callable[[], Any]) -> Callable[[], None]:
    """Register a pre-handoff drain callback executed before launching Setup.exe / update helpers.

    Callbacks run in FIFO registration order to release standalone player windows, WebEngine
    child processes, FFmpeg/proxy subprocesses, and SQLite WAL handles prior to file replacement.
    Returns an idempotent ``unregister()`` callable.
    """
    if not callable(fn):
        raise TypeError(f"Pre-update drain hook must be callable, got {type(fn).__name__}")
    with _drain_hooks_lock:
        if fn not in _pre_update_drain_hooks:
            _pre_update_drain_hooks.append(fn)

    def _unregister() -> None:
        unregister_pre_update_drain_hook(fn)

    return _unregister


def unregister_pre_update_drain_hook(fn: Callable[[], Any]) -> bool:
    """Remove a previously registered pre-update drain hook; return True if removed."""
    with _drain_hooks_lock:
        try:
            _pre_update_drain_hooks.remove(fn)
            return True
        except ValueError:
            return False


def clear_pre_update_drain_hooks() -> None:
    """Clear all registered pre-update drain hooks."""
    with _drain_hooks_lock:
        _pre_update_drain_hooks.clear()


def run_pre_update_drain_hooks(timeout_s: float = 3.0) -> dict[str, Any]:
    """Execute registered pre-update drain hooks sequentially with exception isolation and bounded timeout."""
    with _drain_hooks_lock:
        hooks = list(_pre_update_drain_hooks)

    started = time.monotonic()
    budget = max(0.0, float(timeout_s))
    deadline = started + budget
    ran = 0
    succeeded = 0
    failed = 0
    timed_out = 0
    errors: list[str] = []

    for hook in hooks:
        hook_name = getattr(hook, "__qualname__", None) or getattr(hook, "__name__", None) or repr(hook)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            timed_out += 1
            msg = f"{hook_name}: skipped after total drain timeout ({budget:.2f}s)"
            errors.append(msg)
            log.warning("Pre-update drain hook timed out before start: %s", msg)
            continue

        ran += 1
        hook_err: list[BaseException] = []

        def _invoke(target: Callable[[], Any] = hook, sink: list[BaseException] = hook_err) -> None:
            try:
                target()
            except Exception as exc:  # noqa: BLE001
                sink.append(exc)

        runner = threading.Thread(target=_invoke, name="cozone-pre-update-drain", daemon=True)
        runner.start()
        runner.join(timeout=remaining)
        if runner.is_alive():
            timed_out += 1
            msg = f"{hook_name}: timed out (>{remaining:.2f}s)"
            errors.append(msg)
            log.warning("Pre-update drain hook timed out: %s", msg)
        elif hook_err:
            failed += 1
            msg = f"{hook_name}: {hook_err[0]}"
            errors.append(msg)
            log.warning("Pre-update drain hook failed (isolated): %s", msg)
        else:
            succeeded += 1

    return {
        "total": len(hooks),
        "ran": ran,
        "succeeded": succeeded,
        "failed": failed,
        "timed_out": timed_out,
        "errors": errors,
        "elapsed_s": round(time.monotonic() - started, 4),
    }


def _record_verified_setup(staged_path: Path, expected_sha256: str) -> None:
    """Record a verified staged setup executable and its expected SHA-256 in memory."""
    key = str(Path(staged_path).resolve())
    digest = str(expected_sha256 or "").strip().lower()
    with _setup_lock:
        _verified_setups[key] = digest


def _lookup_verified_setup(staged_path: Path) -> str | None:
    """Look up the in-memory verified SHA-256 recorded for ``staged_path``."""
    resolved = Path(staged_path).resolve()
    key_str = str(resolved)
    norm_str = os.path.normcase(key_str)
    with _setup_lock:
        val = _verified_setups.get(key_str)
        if val is not None:
            return val
        val = _verified_setups.get(resolved)  # type: ignore[arg-type]
        if val is not None:
            return val
        for k, v in _verified_setups.items():
            if os.path.normcase(str(k)) == norm_str:
                return v
    return None


def _prune_verified_setups() -> None:
    """Remove in-memory setup verification entries whose files no longer exist."""
    with _setup_lock:
        stale = [k for k in _verified_setups if not Path(k).is_file()]
        for k in stale:
            _verified_setups.pop(k, None)
_SHA256_LINE_RE = re.compile(r"^\s*([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_GH_DIGEST_SHA256_RE = re.compile(r"^sha256:([0-9a-fA-F]{64})$")
_TAG_URL_RE = re.compile(r"/releases/tag/([^\"/?#\s]+)")
_ASSET_HREF_RE = re.compile(r'href="(/[^"]*/releases/download/[^"]+)"')
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")

# User-customizable files located inside an install directory (never %APPDATA%\COZONE)
# that are preserved across transactional in-place directory swaps.
PRESERVED_INSTALL_CUSTOM_FILES: tuple[str, ...] = (
    "aggregation_sources.json",
    "cinema_sources.json",
    "resource_sources.json",
    "vhub_sources.json",
    "vhub_modules.json",
    "netdisk_sources.json",
    "custom_sources.json",
)


class AppUpdateError(RuntimeError):
    """Raised when checking, downloading, verifying, staging, or applying an app update fails."""


@dataclass(frozen=True)
class AppReleaseInfo:
    version: str
    tag_name: str
    html_url: str
    body: str
    published_at: str
    full_asset_url: str
    full_asset_name: str
    full_asset_size: int
    lite_asset_url: str
    lite_asset_name: str
    lite_asset_size: int
    sha256_url: str
    update_available: bool
    current_version: str
    current_variant: str
    expected_sha256: str = ""


# ====================================================================== version, variant & platform helpers


def parse_version_tuple(ver: str) -> tuple[int, ...]:
    """Parse a semantic-like version string (e.g. ``'v0.83.0'``) into an integer tuple."""
    raw = str(ver or "").strip()
    if raw.startswith(("v", "V")):
        raw = raw[1:].strip()
    if not raw:
        return (0,)
    core = re.split(r"[-+]", raw, maxsplit=1)[0]
    nums = [int(m) for m in re.findall(r"\d+", core)]
    return tuple(nums) if nums else (0,)


def compare_versions(a: str, b: str) -> int:
    """Compare two version strings; return 1 if ``a > b``, -1 if ``a < b``, else 0."""
    va = parse_version_tuple(a)
    vb = parse_version_tuple(b)
    width = max(len(va), len(vb))
    a_pad = va + (0,) * (width - len(va))
    b_pad = vb + (0,) * (width - len(vb))
    if a_pad > b_pad:
        return 1
    if a_pad < b_pad:
        return -1
    return 0


def is_newer_version(latest: str, current: str) -> bool:
    """Return True when ``latest`` is strictly newer than ``current``."""
    return compare_versions(latest, current) > 0


def is_downgrade_version(target: str, current: str) -> bool:
    """Return True when ``target`` is strictly older than ``current``."""
    return compare_versions(target, current) < 0


def detect_running_variant() -> str:
    """Return ``'full'`` when ``PySide6.QtWebEngineWidgets`` is available, else ``'lite'``."""
    mod_name = "PySide6.QtWebEngineWidgets"
    if mod_name in sys.modules:
        return "full" if sys.modules[mod_name] is not None else "lite"
    try:
        return "full" if importlib.util.find_spec(mod_name) is not None else "lite"
    except Exception:  # noqa: BLE001
        return "lite"


def normalize_macos_arch(machine: str | None = None) -> str:
    """Normalize CPU machine architecture for macOS release assets (``'arm64'`` or ``'x86_64'``)."""
    raw = str(machine if machine is not None else platform.machine()).strip().lower()
    if raw in ("arm64", "aarch64"):
        return "arm64"
    if raw in ("x86_64", "amd64", "x64"):
        return "x86_64"
    return raw or "arm64"


# ====================================================================== URL & HTTP helpers


def _validate_url(url: str) -> str:
    """Ensure ``url`` is HTTPS and targets one of :data:`ALLOWED_HOSTS`."""
    raw = str(url or "").strip()
    if not raw:
        raise AppUpdateError("更新链接为空")
    parsed = urllib.parse.urlsplit(raw)
    if parsed.scheme.lower() != "https":
        raise AppUpdateError(f"拒绝非 HTTPS 更新链接: {raw}")
    if parsed.username or parsed.password:
        raise AppUpdateError("拒绝包含凭据的更新链接")
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_HOSTS:
        raise AppUpdateError(f"拒绝不受信任的更新主机: {host or '<empty>'}")
    return raw


def _build_proxies(proxy: str | None) -> dict[str, str] | None:
    p = str(proxy or "").strip()
    if not p:
        return None
    return {"http": p, "https": p}


def _http_get_validated(
    url: str,
    *,
    proxy: str | None = None,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    stream: bool = False,
):
    """Perform an HTTPS GET validating every redirect hop against :data:`ALLOWED_HOSTS`."""
    import requests

    req_headers = {
        "User-Agent": f"COZONE/{_APP_VERSION} (COZONE AppUpdater)",
        **(headers or {}),
    }
    proxies = _build_proxies(proxy)
    current = _validate_url(url)

    session = requests.Session()
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            resp = session.get(
                current,
                headers=req_headers,
                timeout=timeout,
                verify=True,
                allow_redirects=False,
                stream=stream,
                proxies=proxies,
            )
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = resp.headers.get("Location") or ""
                resp.close()
                if not loc:
                    raise AppUpdateError(f"重定向响应缺少 Location: {current}")
                current = _validate_url(urllib.parse.urljoin(current, loc))
                continue
            if not stream:
                session.close()
                return resp
            orig_close = getattr(resp, "close", None)
            closed_flag = False
            finalizer = None

            def _close_resp_and_session() -> None:
                nonlocal closed_flag
                if closed_flag:
                    return
                closed_flag = True
                if finalizer is not None:
                    finalizer.detach()
                try:
                    if callable(orig_close):
                        orig_close()
                finally:
                    session.close()

            try:
                finalizer = weakref.finalize(resp, session.close)
                resp.close = _close_resp_and_session  # type: ignore[method-assign]
            except (AttributeError, TypeError):
                pass
            return resp
        raise AppUpdateError("更新请求重定向次数过多")
    except AppUpdateError:
        session.close()
        raise
    except Exception as exc:  # noqa: BLE001
        session.close()
        raise AppUpdateError(f"网络请求失败: {exc}") from exc


def _call_custom_fetcher(
    fetcher: Callable[..., Any],
    url: str,
    *,
    proxy: str | None = None,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    stream: bool = False,
) -> Any:
    _validate_url(url)
    try:
        return fetcher(url, proxy=proxy, timeout=timeout, headers=headers, stream=stream)
    except TypeError:
        try:
            return fetcher(url, headers=headers)
        except TypeError:
            return fetcher(url)


def _extract_response_parts(resp: Any, fallback_url: str) -> tuple[int, str, bytes, str, dict[str, str]]:
    """Normalize a requests.Response, dict, tuple, str, or bytes into (status, final_url, raw_bytes, text, headers)."""
    if isinstance(resp, dict):
        raw = json.dumps(resp, ensure_ascii=False).encode("utf-8")
        return 200, fallback_url, raw, raw.decode("utf-8"), {}
    if isinstance(resp, tuple) and len(resp) >= 2:
        status = int(resp[0])
        body = resp[1]
        final_url = str(resp[2]) if len(resp) >= 3 else fallback_url
        if isinstance(body, dict):
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            return status, final_url, raw, raw.decode("utf-8"), {}
        if isinstance(body, bytes):
            return status, final_url, body, body.decode("utf-8", errors="replace"), {}
        text = str(body)
        return status, final_url, text.encode("utf-8"), text, {}
    if isinstance(resp, bytes):
        return 200, fallback_url, resp, resp.decode("utf-8", errors="replace"), {}
    if isinstance(resp, str):
        return 200, fallback_url, resp.encode("utf-8"), resp, {}

    status = int(getattr(resp, "status_code", 200))
    final_url = str(getattr(resp, "url", fallback_url) or fallback_url)
    headers = dict(getattr(resp, "headers", {}) or {})
    content = getattr(resp, "content", None)
    if content is None:
        text = str(getattr(resp, "text", "") or "")
        raw = text.encode("utf-8")
    elif isinstance(content, bytes):
        raw = content
        text = getattr(resp, "text", None)
        if not isinstance(text, str):
            text = raw.decode("utf-8", errors="replace")
    else:
        raw = bytes(content)
        text = raw.decode("utf-8", errors="replace")
    return status, final_url, raw, text, headers


def _close_quietly(obj: Any) -> None:
    close_fn = getattr(obj, "close", None)
    if callable(close_fn):
        close_fn()


def _fsync_quietly(fh: Any) -> None:
    fh.flush()
    try:
        os.fsync(fh.fileno())
    except OSError:
        pass


def _normalize_safe_version(raw: str, *, err_prefix: str = "无效版本号") -> str:
    ver = str(raw or "").strip().lstrip("vV").strip()
    if not ver or not _SAFE_VERSION_RE.fullmatch(ver):
        raise AppUpdateError(f"{err_prefix}: {raw!r}")
    return ver


def _resolve_current_exe(current_exe: Path | str | None, *, resolve: bool = False) -> Path | None:
    if current_exe is not None:
        p = Path(current_exe)
    elif getattr(sys, "frozen", False):
        p = Path(sys.executable)
    else:
        return None
    return p.resolve() if resolve else p


def _fetch_response_parts(
    url: str,
    *,
    proxy: str | None = None,
    timeout: float = 10.0,
    headers: dict[str, str] | None = None,
    fetcher: Callable[..., Any] | None = None,
) -> tuple[int, str, bytes, str, dict[str, str]]:
    if fetcher is not None:
        resp = _call_custom_fetcher(fetcher, url, proxy=proxy, timeout=timeout, headers=headers)
    else:
        resp = _http_get_validated(url, proxy=proxy, timeout=timeout, headers=headers)
    try:
        return _extract_response_parts(resp, url)
    finally:
        _close_quietly(resp)


# ====================================================================== asset selection & release checking


def _is_lite_asset_name(low_name: str) -> bool:
    return "lite" in low_name


def is_windows_setup(info: AppReleaseInfo) -> bool:
    match = _WIN_SETUP_RE.fullmatch(info.full_asset_name or "")
    return bool(match and match[1] == info.version)


def _check_setup_source(info: AppReleaseInfo) -> None:
    """Bind the executable and checksum to the same official repository and tag."""
    if not is_windows_setup(info) or info.tag_name not in (info.version, f"v{info.version}", f"V{info.version}"):
        raise AppUpdateError("缺少匹配当前发布版本的 Windows EXE 安装包")
    base = f"https://github.com/{GITHUB_REPO}/releases/download/{info.tag_name}/"
    if info.full_asset_url != base + info.full_asset_name:
        raise AppUpdateError("安装程序必须来自当前版本的官方发布页")
    if info.sha256_url != base + _WIN_SUMS:
        raise AppUpdateError(f"缺少对应发布版本的官方 {_WIN_SUMS} 校验清单")


def _matches_macos_arch(low_name: str, arch: str) -> bool:
    if "win64" in low_name or "win32" in low_name or "windows" in low_name:
        return False
    if arch == "arm64":
        if "x86_64" in low_name or "amd64" in low_name:
            return False
        return "arm64" in low_name or "aarch64" in low_name
    if arch == "x86_64":
        if "arm64" in low_name or "aarch64" in low_name:
            return False
        return "x86_64" in low_name or "amd64" in low_name or "intel" in low_name
    return arch in low_name


def select_release_asset(
    assets_or_info: AppReleaseInfo | Iterable[dict[str, Any]],
    variant: str | None = None,
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> dict[str, Any] | None:
    """Select the release asset matching ``sys_platform``, ``machine``, and ``variant`` ('full' or 'lite').

    - On ``darwin`` + ``arm64``: selects ``COZONE-macos-arm64-*.dmg`` (or ``-lite-``).
    - On ``darwin`` + ``x86_64``: selects ``COZONE-macos-x86_64-*.dmg`` (or ``-lite-``).
    - On Windows: selects only the full EXE setup, including for migrating Lite users.

    Enforces :func:`_validate_url` on the chosen asset URL.
    """
    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    want_lite = str(variant or "").strip().lower() == "lite"
    if variant is None:
        if plat != "darwin":
            want_lite = False
        elif isinstance(assets_or_info, AppReleaseInfo):
            want_lite = str(assets_or_info.current_variant or "").strip().lower() == "lite"
        else:
            want_lite = detect_running_variant() == "lite"
    chosen_variant = "lite" if want_lite else "full"

    if isinstance(assets_or_info, AppReleaseInfo):
        if plat != "darwin":
            if want_lite or not is_windows_setup(assets_or_info):
                return None
            _check_setup_source(assets_or_info)
        url = assets_or_info.lite_asset_url if want_lite else assets_or_info.full_asset_url
        name = assets_or_info.lite_asset_name if want_lite else assets_or_info.full_asset_name
        size = int((assets_or_info.lite_asset_size if want_lite else assets_or_info.full_asset_size) or 0)
        if not url:
            return None
        _validate_url(url)
        return {
            "name": name,
            "browser_download_url": url,
            "url": url,
            "size": size,
            "variant": chosen_variant,
            "platform": plat,
        }

    candidates: list[tuple[int, dict[str, Any]]] = []
    arch = normalize_macos_arch(machine) if plat == "darwin" else "x86_64"

    for item in assets_or_info:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or item.get("url") or "").strip()
        size = int(item.get("size") or 0)
        if not name or not url:
            continue
        low = name.lower()
        is_lite = _is_lite_asset_name(low)
        if is_lite != want_lite:
            continue

        if plat == "darwin":
            if not low.endswith(".dmg"):
                continue
            if not _matches_macos_arch(low, arch):
                continue
            prio = 0 if low.startswith(f"cozone-macos-{arch}-") else 1
            candidates.append(
                (
                    prio,
                    {
                        "name": name,
                        "browser_download_url": url,
                        "url": url,
                        "size": size,
                        "variant": chosen_variant,
                        "platform": "darwin",
                        "arch": arch,
                    },
                )
            )
        else:
            if not _WIN_SETUP_RE.fullmatch(name):
                continue
            candidates.append(
                (
                    0,
                    {
                        "name": name,
                        "browser_download_url": url,
                        "url": url,
                        "size": size,
                        "variant": chosen_variant,
                        "platform": plat,
                        "arch": "win64",
                    },
                )
            )

    if not candidates:
        return None
    if plat != "darwin" and len(candidates) > 1:
        raise AppUpdateError("当前发布包含多个 Windows 安装程序，无法确定更新包")
    candidates.sort(key=lambda pair: pair[0])
    best = candidates[0][1]
    _validate_url(best["browser_download_url"])
    return best


def _select_sha256_url(
    assets: Iterable[dict[str, Any]],
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> str:
    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    arch = normalize_macos_arch(machine) if plat == "darwin" else "win64"

    sums: list[tuple[int, str]] = []
    for item in assets:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        url = str(item.get("browser_download_url") or item.get("url") or "").strip()
        if not name or not url:
            continue
        low = name.lower()
        if not (low == "sha256sums.txt" or ("sha256" in low and low.endswith(".txt"))):
            continue
        if plat == "darwin":
            if low == f"sha256sums-macos-{arch}.txt":
                sums.append((0, url))
            elif "macos" in low and arch in low:
                sums.append((1, url))
            elif low == "sha256sums-macos.txt":
                sums.append((2, url))
            elif low == "sha256sums.txt":
                sums.append((3, url))
            elif "win" not in low:
                sums.append((4, url))
        else:
            if name == _WIN_SUMS:
                sums.append((0, url))

    if not sums:
        return ""
    if plat != "darwin" and len(sums) > 1:
        raise AppUpdateError("Windows 发布校验清单重复")
    sums.sort(key=lambda pair: pair[0])
    return sums[0][1]


def _classify_assets(
    assets: list[dict[str, Any]],
    *,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> tuple[str, str, int, str, str, int, str]:
    full_sel = select_release_asset(assets, "full", sys_platform=sys_platform, machine=machine)
    lite_sel = select_release_asset(assets, "lite", sys_platform=sys_platform, machine=machine)
    sha256_url = _select_sha256_url(assets, sys_platform=sys_platform, machine=machine)

    full_url = full_sel["browser_download_url"] if full_sel else ""
    full_name = full_sel["name"] if full_sel else ""
    full_size = int(full_sel["size"]) if full_sel else 0

    lite_url = lite_sel["browser_download_url"] if lite_sel else ""
    lite_name = lite_sel["name"] if lite_sel else ""
    lite_size = int(lite_sel["size"]) if lite_sel else 0

    return full_url, full_name, full_size, lite_url, lite_name, lite_size, sha256_url


def _build_release_info(
    *,
    tag_name: str,
    html_url: str,
    body: str,
    published_at: str,
    assets: list[dict[str, Any]],
    current_version: str,
    current_variant: str,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> AppReleaseInfo:
    clean_tag = str(tag_name or "").strip()
    version = _normalize_safe_version(clean_tag, err_prefix="发布版本号非法或缺失")

    windows = str(sys_platform if sys_platform is not None else sys.platform).lower() != "darwin"
    setup_name = f"COZONE-Setup-win64-v{version}.exe"
    if windows:
        assets = [a for a in assets if isinstance(a, dict) and a.get("name") in (setup_name, _WIN_SUMS)]
    full_url, full_name, full_size, lite_url, lite_name, lite_size, sha256_url = _classify_assets(
        assets,
        sys_platform=sys_platform,
        machine=machine,
    )
    for asset_url in (full_url, lite_url, sha256_url):
        if asset_url:
            _validate_url(asset_url)

    final_html_url = str(html_url or f"https://github.com/{GITHUB_REPO}/releases/tag/{clean_tag}").strip()
    _validate_url(final_html_url)

    expected = ""
    if windows and full_url:
        digest = next((a.get("digest") for a in assets if a.get("name") == full_name), None)
        if digest:
            m_dig = _GH_DIGEST_SHA256_RE.fullmatch(str(digest))
            if not m_dig:
                raise AppUpdateError("GitHub 发布资产摘要格式无效")
            expected = m_dig.group(1).lower()
    info = AppReleaseInfo(
        version=version,
        tag_name=clean_tag,
        html_url=final_html_url,
        body=str(body or ""),
        published_at=str(published_at or "").strip(),
        full_asset_url=full_url,
        full_asset_name=full_name,
        full_asset_size=full_size,
        lite_asset_url=lite_url,
        lite_asset_name=lite_name,
        lite_asset_size=lite_size,
        sha256_url=sha256_url,
        update_available=is_newer_version(version, current_version),
        current_version=current_version,
        current_variant=current_variant,
        expected_sha256=expected,
    )
    if windows and full_url and sha256_url:
        _check_setup_source(info)
    return info


def _check_via_web_fallback(
    *,
    current_version: str,
    current_variant: str,
    proxy: str | None,
    timeout: float,
    fetcher: Callable[..., Any] | None,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> AppReleaseInfo:
    headers = {"Accept": "text/html,application/xhtml+xml"}
    status, final_url, _raw, html_text, _hdrs = _fetch_response_parts(
        RELEASES_WEB_URL,
        proxy=proxy,
        timeout=timeout,
        headers=headers,
        fetcher=fetcher,
    )

    if status >= 400:
        raise AppUpdateError(f"GitHub 发布页请求失败 (HTTP {status})")

    tag_name = ""
    m_url = _TAG_URL_RE.search(final_url)
    if m_url:
        tag_name = urllib.parse.unquote(m_url.group(1))
    else:
        m_html = _TAG_URL_RE.search(html_text)
        if m_html:
            tag_name = urllib.parse.unquote(m_html.group(1))
    if not tag_name:
        raise AppUpdateError("无法从 GitHub 发布页解析最新版本号")

    expanded_url = f"https://github.com/{GITHUB_REPO}/releases/expanded_assets/{urllib.parse.quote(tag_name, safe='')}"
    exp_status, _exp_final, _exp_raw, exp_html, _exp_hdrs = _fetch_response_parts(
        expanded_url,
        proxy=proxy,
        timeout=timeout,
        headers=headers,
        fetcher=fetcher,
    )

    if exp_status >= 400:
        raise AppUpdateError(f"GitHub 资源列表请求失败 (HTTP {exp_status})")

    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel_href in _ASSET_HREF_RE.findall(exp_html):
        full_dl_url = urllib.parse.urljoin("https://github.com", rel_href)
        if full_dl_url in seen:
            continue
        seen.add(full_dl_url)
        name = urllib.parse.unquote(PurePosixPath(urllib.parse.urlsplit(full_dl_url).path).name)
        assets.append({"name": name, "browser_download_url": full_dl_url, "size": 0})

    return _build_release_info(
        tag_name=tag_name,
        html_url=f"https://github.com/{GITHUB_REPO}/releases/tag/{tag_name}",
        body="",
        published_at="",
        assets=assets,
        current_version=current_version,
        current_variant=current_variant,
        sys_platform=sys_platform,
        machine=machine,
    )


def _check_latest_release_once(
    *,
    cur_ver: str,
    cur_variant: str,
    proxy: str | None,
    timeout: float,
    fetcher: Callable[..., Any] | None,
    sys_platform: str | None,
    machine: str | None,
) -> AppReleaseInfo:
    api_headers = {"Accept": "application/vnd.github+json"}
    status, _final_url, _raw, text, _hdrs = _fetch_response_parts(
        RELEASES_API_URL,
        proxy=proxy,
        timeout=timeout,
        headers=api_headers,
        fetcher=fetcher,
    )

    if status in (403, 429):
        log.info("GitHub API rate-limited (HTTP %s); falling back to releases web page", status)
        return _check_via_web_fallback(
            current_version=cur_ver,
            current_variant=cur_variant,
            proxy=proxy,
            timeout=timeout,
            fetcher=fetcher,
            sys_platform=sys_platform,
            machine=machine,
        )

    if status >= 400:
        raise AppUpdateError(f"检查更新失败 (HTTP {status})")

    try:
        payload = json.loads(text)
    except Exception as exc:  # noqa: BLE001
        raise AppUpdateError(f"解析 GitHub Release JSON 失败: {exc}") from exc

    if not isinstance(payload, dict):
        raise AppUpdateError("GitHub Release 响应格式无效")

    return _build_release_info(
        tag_name=str(payload.get("tag_name") or ""),
        html_url=str(payload.get("html_url") or ""),
        body=str(payload.get("body") or ""),
        published_at=str(payload.get("published_at") or ""),
        assets=list(payload.get("assets") or []),
        current_version=cur_ver,
        current_variant=cur_variant,
        sys_platform=sys_platform,
        machine=machine,
    )


def check_latest_release(
    *,
    current_version: str | None = None,
    proxy: str | None = None,
    timeout: float = 10.0,
    fetcher: Callable[..., Any] | None = None,
    allow_in_tests: bool = False,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> AppReleaseInfo:
    """Query GitHub Releases for the latest COZONE release.

    Validates HTTPS and every redirect hop against :data:`ALLOWED_HOSTS`.
    Falls back to parsing the GitHub Releases web page + ``expanded_assets``
    when the REST API returns HTTP 403 or 429 (rate-limit).
    When ``fetcher is None`` and a non-empty ``proxy`` fails, retries once directly
    over HTTPS without a proxy.
    """
    if (
        (os.environ.get("PYTEST_CURRENT_TEST") or os.environ.get("OG_SKIP_UPDATE_CHECK") == "1")
        and fetcher is None
        and not allow_in_tests
    ):
        raise AppUpdateError("测试环境已禁用自动联网检查")

    cur_ver = str(current_version if current_version is not None else _APP_VERSION).strip().lstrip("vV")
    cur_variant = detect_running_variant()
    has_proxy = bool(str(proxy or "").strip())

    try:
        return _check_latest_release_once(
            cur_ver=cur_ver,
            cur_variant=cur_variant,
            proxy=proxy,
            timeout=timeout,
            fetcher=fetcher,
            sys_platform=sys_platform,
            machine=machine,
        )
    except Exception as exc:  # noqa: BLE001
        if fetcher is None and has_proxy:
            log.warning("Proxy update check failed (%s); retrying direct HTTPS", exc)
            return _check_latest_release_once(
                cur_ver=cur_ver,
                cur_variant=cur_variant,
                proxy=None,
                timeout=timeout,
                fetcher=None,
                sys_platform=sys_platform,
                machine=machine,
            )
        raise


# ====================================================================== download, verify & stage


def _default_staging_root() -> Path:
    local_appdata = os.environ.get("LOCALAPPDATA")
    if local_appdata:
        return Path(local_appdata) / "Temp" / "og" / "app_update"
    return Path(tempfile.gettempdir()) / "og" / "app_update"


def _parse_sha256sums(text: str) -> dict[str, str]:
    table: dict[str, str] = {}
    for line in str(text or "").lstrip("\ufeff").splitlines():
        m = _SHA256_LINE_RE.match(line)
        if not m:
            continue
        digest, raw_name = m.group(1).lower(), m.group(2).strip()
        base = os.path.basename(raw_name.replace("\\", "/"))
        if base:
            table[base] = digest
            table[base.lower()] = digest
    return table


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    """Atomically write ``data`` to ``dest`` via a sibling temp file + fsync + os.replace."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            _fsync_quietly(fh)
        os.replace(tmp, dest)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _part_meta_path(part: Path) -> Path:
    return part.with_name(part.name + ".meta")


def _read_part_meta(part: Path) -> dict[str, Any]:
    meta_file = _part_meta_path(part)
    try:
        if not meta_file.is_symlink() and meta_file.is_file():
            payload = json.loads(meta_file.read_text(encoding="utf-8", errors="replace"))
            if isinstance(payload, dict):
                return payload
    except Exception:  # noqa: BLE001
        pass
    return {}


def _write_part_meta(part: Path, meta: dict[str, Any]) -> None:
    meta_file = _part_meta_path(part)
    try:
        _atomic_write_bytes(meta_file, json.dumps(meta, ensure_ascii=False).encode("utf-8"))
    except Exception:  # noqa: BLE001
        pass


def _remove_part_files(part: Path) -> None:
    for candidate in (part, _part_meta_path(part)):
        try:
            if candidate.exists() or candidate.is_symlink():
                candidate.unlink()
        except OSError:
            pass


def _partial_download_path(info: AppReleaseInfo | None, staging_root: Path | None = None) -> Path | None:
    if info is None:
        return None
    ver = str(info.version or "").strip().lstrip("vV")
    asset_name = os.path.basename(str(info.full_asset_name or info.lite_asset_name or "").replace("\\", "/"))
    if not ver or not asset_name or not _SAFE_VERSION_RE.fullmatch(ver) or not _SAFE_FILENAME_RE.fullmatch(asset_name):
        return None
    root = Path(staging_root) if staging_root is not None else _default_staging_root()
    return root / f"v{ver}" / f"{asset_name}.part"


def remove_partial_download(info: AppReleaseInfo | None, staging_root: Path | None = None) -> bool:
    """Remove only the ``.part`` (+ ``.part.meta``) of ``info``'s release; other releases are untouched."""
    part = _partial_download_path(info, staging_root)
    if part is None:
        return False
    existed = part.exists() or part.is_symlink()
    _remove_part_files(part)
    return existed


def _is_resumable_part(part: Path) -> bool:
    """A ``.part`` is worth keeping across restarts only with complete, consistent metadata."""
    try:
        if part.is_symlink() or not part.is_file():
            return False
        size = int(part.stat().st_size)
        meta = _read_part_meta(part)
        total = int(meta.get("total_size") or 0)
    except (OSError, TypeError, ValueError):
        return False
    url = str(meta.get("url") or "").strip()
    sha = str(meta.get("expected_sha256") or "").strip()
    return bool(url and _SHA256_HEX_RE.fullmatch(sha) and 0 < size < total)


def inspect_partial_download(info: AppReleaseInfo | None, staging_root: Path | None = None) -> int:
    """Return byte count of an existing resumable ``.part`` file for ``info``, or 0 if none exists."""
    part = _partial_download_path(info, staging_root)
    if part is None:
        return 0
    try:
        if not part.is_symlink() and part.is_file():
            sz = int(part.stat().st_size)
            total = int(info.full_asset_size or info.lite_asset_size or 0)
            if sz > 0 and (total <= 0 or sz < total):
                return sz
    except OSError:
        pass
    return 0


def cleanup_partial_downloads(staging_root: Path | None = None) -> int:
    """Remove leftover ``*.part`` (and ``*.part.meta``) temporary download files under ``staging_root``."""
    root = Path(staging_root) if staging_root is not None else _default_staging_root()
    if not root.exists():
        return 0
    removed = 0
    try:
        for meta in list(root.rglob("*.part.meta")):
            try:
                if meta.is_file() or meta.is_symlink():
                    meta.unlink()
            except OSError:
                pass
        for part in list(root.rglob("*.part")):
            try:
                if part.is_file() or part.is_symlink():
                    part.unlink()
                    removed += 1
            except OSError:
                pass
    except OSError:
        pass
    return removed


def _resp_header(hdrs: Any, key: str) -> str:
    k_low = key.lower()
    if hasattr(hdrs, "get"):
        val = hdrs.get(key)
        if val is not None:
            return str(val).strip()
        val = hdrs.get(k_low)
        if val is not None:
            return str(val).strip()
    if hasattr(hdrs, "items"):
        for hk, hv in hdrs.items():
            if str(hk).lower() == k_low and hv is not None:
                return str(hv).strip()
    return ""


def _hash_existing_part_prefix(
    part: Path,
    expected_len: int,
    *,
    cancel_check: Callable[[], bool] | None = None,
) -> hashlib._Hash:
    hasher = hashlib.sha256()
    read_total = 0
    with part.open("rb") as fh:
        while True:
            if callable(cancel_check) and cancel_check():
                raise AppUpdateError("已取消更新")
            chunk = fh.read(_CHUNK_BYTES)
            if not chunk:
                break
            hasher.update(chunk)
            read_total += len(chunk)
    if read_total != expected_len:
        raise AppUpdateError(f"本地续传分片长度变化 ({read_total} != {expected_len})")
    return hasher


def _download_to_part_once(
    url: str,
    part: Path,
    *,
    proxy: str | None = None,
    timeout: float = 30.0,
    expected_size: int = 0,
    expected_sha256: str = "",
    max_bytes: int = 0,
    fetcher: Callable[..., Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_chunk: Callable[[int, int], None] | None = None,
    on_resume: Callable[[int, int], None] | None = None,
    allow_resume: bool = False,
    _allow_range_retry: bool = True,
) -> tuple[str, int]:
    """Stream ``url`` into ``part`` supporting HTTP 206 Range resume with safe 200/mismatch fallback."""
    if callable(cancel_check) and cancel_check():
        _remove_part_files(part)
        raise AppUpdateError("已取消更新")
    if max_bytes > 0 and expected_size > max_bytes:
        _remove_part_files(part)
        raise AppUpdateError(f"安装包体积超出安全限制: {expected_size} 字节")

    resume_offset = 0
    saved_meta: dict[str, Any] = {}
    want_sha = str(expected_sha256 or "").strip().lower()
    if allow_resume and _allow_range_retry:
        if part.is_symlink() or (part.exists() and not part.is_file()):
            _remove_part_files(part)
        elif part.is_file():
            try:
                st_size = int(part.stat().st_size)
            except OSError:
                st_size = 0
            saved_meta = _read_part_meta(part)
            meta_url = str(saved_meta.get("url") or "").strip()
            meta_sha = str(saved_meta.get("expected_sha256") or "").strip().lower()
            try:
                meta_total = int(saved_meta.get("total_size") or 0)
            except (TypeError, ValueError):
                meta_total = 0
            invalid_existing = (
                st_size <= 0
                or (max_bytes > 0 and st_size >= max_bytes)
                or (expected_size > 0 and st_size >= expected_size)
                or (meta_total > 0 and st_size >= meta_total)
                or (meta_url and meta_url != url)
                or (want_sha and meta_sha and meta_sha != want_sha)
                or (expected_size > 0 and meta_total > 0 and meta_total != expected_size)
            )
            if invalid_existing:
                _remove_part_files(part)
                saved_meta = {}
            else:
                resume_offset = st_size
    elif not allow_resume:
        _remove_part_files(part)

    req_headers = {"Range": f"bytes={resume_offset}-"} if resume_offset > 0 else None
    if fetcher is not None:
        resp = _call_custom_fetcher(
            fetcher, url, proxy=proxy, timeout=timeout, headers=req_headers, stream=True
        )
    else:
        resp = _http_get_validated(
            url, proxy=proxy, timeout=timeout, headers=req_headers, stream=True
        )

    done = 0
    non_resumable_failure = False
    restart_full_download = False
    try:
        if isinstance(resp, (bytes, bytearray, str)):
            _remove_part_files(part)
            hasher = hashlib.sha256()
            data = resp.encode("utf-8") if isinstance(resp, str) else bytes(resp)
            if callable(cancel_check) and cancel_check():
                raise AppUpdateError("已取消更新")
            if max_bytes > 0 and len(data) > max_bytes:
                non_resumable_failure = True
                raise AppUpdateError(f"安装包体积超出安全限制: {len(data)} 字节")
            with part.open("wb") as fh:
                if data:
                    fh.write(data)
                    hasher.update(data)
                _fsync_quietly(fh)
            done = len(data)
            if on_chunk:
                on_chunk(done, done or expected_size)
        else:
            status = int(getattr(resp, "status_code", 200))
            hdrs = getattr(resp, "headers", None) or {}
            if resume_offset > 0 and status == 416 and _allow_range_retry:
                restart_full_download = True
            elif status >= 400:
                raise AppUpdateError(f"下载失败 (HTTP {status}): {url}")
            else:
                resp_etag = _resp_header(hdrs, "ETag")
                cl_raw = _resp_header(hdrs, "Content-Length")
                cr_raw = _resp_header(hdrs, "Content-Range")
                cl_val = -1
                if cl_raw:
                    try:
                        cl_val = int(cl_raw)
                    except (TypeError, ValueError):
                        cl_val = -2

                use_append = False
                total = expected_size
                expected_stream_bytes = -1

                if resume_offset > 0 and status == 206:
                    saved_etag = str(saved_meta.get("etag") or "").strip()
                    try:
                        saved_total = int(saved_meta.get("total_size") or 0)
                    except (TypeError, ValueError):
                        saved_total = 0
                    etag_mismatch = bool(saved_etag and resp_etag and saved_etag != resp_etag)
                    range_mismatch = False
                    cr_total_int = 0
                    cr_span = 0

                    if cr_raw:
                        m_cr = _CONTENT_RANGE_RE.match(cr_raw)
                        if not m_cr:
                            range_mismatch = True
                        else:
                            cr_start = int(m_cr.group(1))
                            cr_end = int(m_cr.group(2))
                            cr_tot_s = m_cr.group(3)
                            if cr_start != resume_offset or cr_end < cr_start:
                                range_mismatch = True
                            else:
                                cr_span = cr_end - cr_start + 1
                            if cr_tot_s != "*":
                                cr_total_int = int(cr_tot_s)
                                if cr_end >= cr_total_int:
                                    range_mismatch = True
                                if expected_size > 0 and cr_total_int != expected_size:
                                    range_mismatch = True
                                if saved_total > 0 and cr_total_int != saved_total:
                                    range_mismatch = True

                    # A 206 is only appended when Content-Range proves it is exactly the missing tail.
                    ref_total = cr_total_int or saved_total or expected_size
                    if cr_span <= 0 or ref_total <= 0 or resume_offset + cr_span != ref_total:
                        range_mismatch = True
                    if cl_raw:
                        if cl_val <= 0:
                            range_mismatch = True
                        elif cr_span > 0 and cl_val != cr_span:
                            range_mismatch = True

                    if etag_mismatch or range_mismatch:
                        log.info(
                            "HTTP 206 Range validation mismatch for %s (etag_mismatch=%s, range_mismatch=%s); "
                            "truncating .part and restarting full download",
                            part.name,
                            etag_mismatch,
                            range_mismatch,
                        )
                        if _allow_range_retry:
                            restart_full_download = True
                        else:
                            non_resumable_failure = True
                            raise AppUpdateError("服务器分段响应头不匹配，无法安全续传")
                    else:
                        use_append = True
                        expected_stream_bytes = cl_val if cl_val > 0 else cr_span
                        total = (
                            cr_total_int
                            or saved_total
                            or expected_size
                            or (resume_offset + expected_stream_bytes if expected_stream_bytes > 0 else 0)
                        )
                else:
                    # Server returned 200 (or initial download from offset 0): safely truncate and write from 0
                    if resume_offset > 0:
                        log.info(
                            "Server returned HTTP %s instead of 206 for %s; truncating .part and downloading from 0",
                            status,
                            part.name,
                        )
                        _remove_part_files(part)
                        resume_offset = 0
                    if cl_val > 0:
                        total = cl_val
                        expected_stream_bytes = cl_val

                if not restart_full_download:
                    if max_bytes > 0 and total > max_bytes:
                        non_resumable_failure = True
                        raise AppUpdateError(f"安装包体积超出安全限制: {total} 字节")

                    if use_append:
                        try:
                            hasher = _hash_existing_part_prefix(
                                part, resume_offset, cancel_check=cancel_check
                            )
                        except AppUpdateError:
                            if _allow_range_retry and not (callable(cancel_check) and cancel_check()):
                                restart_full_download = True
                            else:
                                raise
                        if not restart_full_download:
                            done = resume_offset
                    else:
                        hasher = hashlib.sha256()
                        done = 0

                if not restart_full_download:
                    if allow_resume:
                        _write_part_meta(
                            part,
                            {
                                "url": url,
                                "etag": (resp_etag or str(saved_meta.get("etag") or "")) if use_append else resp_etag,
                                "total_size": total,
                                "expected_sha256": want_sha,
                            },
                        )
                    if use_append:
                        if callable(on_resume):
                            on_resume(resume_offset, total)
                        if on_chunk:
                            on_chunk(done, total)

                    file_mode = "ab" if use_append else "wb"
                    streamed_this_req = 0
                    iter_content = getattr(resp, "iter_content", None)

                    def _iter_stream_chunks():
                        if callable(iter_content):
                            yield from iter_content(chunk_size=_CHUNK_BYTES)
                        else:
                            while True:
                                buf = resp.read(_CHUNK_BYTES)
                                if not buf:
                                    break
                                yield buf

                    with part.open(file_mode) as fh:
                        if callable(iter_content) or hasattr(resp, "read"):
                            for chunk in _iter_stream_chunks():
                                if callable(cancel_check) and cancel_check():
                                    raise AppUpdateError("已取消更新")
                                if not chunk:
                                    continue
                                if max_bytes > 0 and done + len(chunk) > max_bytes:
                                    non_resumable_failure = True
                                    raise AppUpdateError(f"安装包体积超出安全限制 (>{max_bytes} 字节)")
                                fh.write(chunk)
                                hasher.update(chunk)
                                done += len(chunk)
                                streamed_this_req += len(chunk)
                                if on_chunk:
                                    on_chunk(done, total)
                        else:
                            raw = getattr(resp, "content", b"")
                            if isinstance(raw, str):
                                raw = raw.encode("utf-8")
                            if callable(cancel_check) and cancel_check():
                                raise AppUpdateError("已取消更新")
                            if max_bytes > 0 and done + len(raw) > max_bytes:
                                non_resumable_failure = True
                                raise AppUpdateError(f"安装包体积超出安全限制: {done + len(raw)} 字节")
                            if raw:
                                fh.write(raw)
                                hasher.update(raw)
                            done += len(raw)
                            streamed_this_req += len(raw)
                            if on_chunk:
                                on_chunk(done, total or done)
                        _fsync_quietly(fh)

                    if expected_stream_bytes > 0 and streamed_this_req != expected_stream_bytes:
                        if streamed_this_req > expected_stream_bytes:
                            non_resumable_failure = True
                            raise AppUpdateError(
                                f"下载字节数超出响应声明 ({streamed_this_req} > {expected_stream_bytes})"
                            )
                        raise AppUpdateError(
                            f"下载连接中断（已接收 {done} / {total or (resume_offset + expected_stream_bytes)} 字节）"
                        )
                    if expected_stream_bytes <= 0 and total > 0 and done < total:
                        # No length header: the release metadata still tells us the stream ended early.
                        raise AppUpdateError(f"下载连接中断（已接收 {done} / {total} 字节）")

        if not restart_full_download:
            if callable(cancel_check) and cancel_check():
                raise AppUpdateError("已取消更新")
            return hasher.hexdigest(), done
    except Exception as exc:
        is_cancelled = bool(callable(cancel_check) and cancel_check())
        keep_partial = False
        if allow_resume and not is_cancelled and not non_resumable_failure:
            try:
                keep_partial = not part.is_symlink() and part.is_file() and part.stat().st_size > 0
            except OSError:
                keep_partial = False
        if not keep_partial:
            _remove_part_files(part)
        if isinstance(exc, AppUpdateError):
            raise
        raise AppUpdateError(f"下载传输中断: {exc}") from exc
    finally:
        _close_quietly(resp)

    _remove_part_files(part)
    return _download_to_part_once(
        url,
        part,
        proxy=proxy,
        timeout=timeout,
        expected_size=expected_size,
        expected_sha256=expected_sha256,
        max_bytes=max_bytes,
        fetcher=fetcher,
        cancel_check=cancel_check,
        on_chunk=on_chunk,
        on_resume=on_resume,
        allow_resume=allow_resume,
        _allow_range_retry=False,
    )


def _download_to_part(
    url: str,
    part: Path,
    *,
    proxy: str | None = None,
    timeout: float = 30.0,
    expected_size: int = 0,
    expected_sha256: str = "",
    max_bytes: int = 0,
    fetcher: Callable[..., Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_chunk: Callable[[int, int], None] | None = None,
    on_resume: Callable[[int, int], None] | None = None,
    allow_resume: bool = False,
) -> tuple[str, int]:
    """Stream ``url`` into ``part`` with direct-HTTPS fallback on proxy failure."""
    _validate_url(url)
    part.parent.mkdir(parents=True, exist_ok=True)
    has_proxy = bool(str(proxy or "").strip())

    try:
        return _download_to_part_once(
            url,
            part,
            proxy=proxy,
            timeout=timeout,
            expected_size=expected_size,
            expected_sha256=expected_sha256,
            max_bytes=max_bytes,
            fetcher=fetcher,
            cancel_check=cancel_check,
            on_chunk=on_chunk,
            on_resume=on_resume,
            allow_resume=allow_resume,
        )
    except Exception as exc:  # noqa: BLE001
        if fetcher is None and has_proxy and not (callable(cancel_check) and cancel_check()):
            log.warning("Proxy download failed for %s (%s); retrying direct HTTPS", url, exc)
            return _download_to_part_once(
                url,
                part,
                proxy=None,
                timeout=timeout,
                expected_size=expected_size,
                expected_sha256=expected_sha256,
                max_bytes=max_bytes,
                fetcher=None,
                cancel_check=cancel_check,
                on_chunk=on_chunk,
                on_resume=on_resume,
                allow_resume=allow_resume,
            )
        raise


def _download_to_file(
    url: str,
    dest: Path,
    *,
    proxy: str | None = None,
    timeout: float = 30.0,
    expected_size: int = 0,
    fetcher: Callable[..., Any] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    on_chunk: Callable[[int, int], None] | None = None,
    allow_empty: bool = False,
) -> str:
    """Stream ``url`` to ``dest`` via a ``.part`` temp file, atomically rename, and return SHA-256."""
    part = dest.with_name(dest.name + ".part")
    digest, written = _download_to_part(
        url,
        part,
        proxy=proxy,
        timeout=timeout,
        expected_size=expected_size,
        fetcher=fetcher,
        cancel_check=cancel_check,
        on_chunk=on_chunk,
    )
    try:
        if not allow_empty and (written <= 0 or not part.is_file() or part.stat().st_size <= 0):
            raise AppUpdateError(f"下载的文件为空 (0 字节): {dest.name}")
        if callable(cancel_check) and cancel_check():
            raise AppUpdateError("已取消更新")
        os.replace(part, dest)
        return digest
    except Exception:
        try:
            if part.exists():
                part.unlink()
        except OSError:
            pass
        raise


def make_minimal_pe_bytes(extra_payload: bytes = b"") -> bytes:
    """Build a minimal valid Windows PE binary (DOS MZ header + ``e_lfanew=0x40`` + ``PE\\0\\0`` + payload)."""
    dos_header = b"MZ" + (b"\x00" * (0x3C - 2)) + struct.pack("<I", 0x40)
    return dos_header + b"PE\x00\x00" + bytes(extra_payload)


def _validate_pe_stream(fh: BinaryIO, file_size: int) -> None:
    """Validate DOS MZ header, ``e_lfanew`` bounds, and ``PE\\0\\0`` signature on an open binary stream."""
    if file_size <= 0:
        raise AppUpdateError("安装包为空文件 (0 字节)，已拒绝")
    if file_size < 68:
        raise AppUpdateError(f"安装包不是有效的 Windows PE 可执行文件（文件过短: {file_size} 字节）")
    if file_size > _MAX_SETUP_BYTES:
        raise AppUpdateError(f"安装包体积超出安全限制: {file_size} 字节")

    fh.seek(0)
    header = fh.read(64)
    if len(header) < 64 or header[:2] != b"MZ":
        raise AppUpdateError("安装包不是有效的 Windows PE 可执行文件（缺少 MZ 文件头）")

    e_lfanew = struct.unpack_from("<I", header, 0x3C)[0]
    if e_lfanew < 0x40 or e_lfanew + 4 > file_size:
        raise AppUpdateError(f"安装包不是有效的 Windows PE 可执行文件（PE 头偏移 e_lfanew={e_lfanew} 无效或越界）")

    fh.seek(e_lfanew)
    pe_sig = fh.read(4)
    if pe_sig != b"PE\x00\x00":
        raise AppUpdateError("安装包不是有效的 Windows PE 可执行文件（缺少 PE 签名）")


def _validate_pe_executable(path: Path) -> None:
    """Verify ``path`` is a regular file containing a structurally valid Windows PE header."""
    p = Path(path)
    try:
        st = os.lstat(p)
    except OSError as exc:
        raise AppUpdateError(f"无法读取安装包文件: {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise AppUpdateError(f"安装包路径不是有效文件: {p.name}")
    try:
        with p.open("rb") as fh:
            _validate_pe_stream(fh, int(st.st_size))
    except AppUpdateError:
        raise
    except OSError as exc:
        raise AppUpdateError(f"读取安装包 PE 头失败: {exc}") from exc


def _sha256_and_validate_pe_file(path: Path, *, max_bytes: int = _MAX_SETUP_BYTES) -> str:
    """Validate PE header and compute SHA-256 on one open file handle to minimize TOCTOU exposure."""
    p = Path(path)
    try:
        lst = os.lstat(p)
    except OSError as exc:
        raise AppUpdateError(f"无法读取安装包文件: {exc}") from exc
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        raise AppUpdateError(f"安装包路径不是有效文件: {p.name}")
    try:
        with p.open("rb") as fh:
            fst = os.fstat(fh.fileno())
            if not stat.S_ISREG(fst.st_mode):
                raise AppUpdateError(f"安装包路径不是常规文件: {p.name}")
            file_size = int(fst.st_size)
            _validate_pe_stream(fh, file_size)
            fh.seek(0)
            hasher = hashlib.sha256()
            total = 0
            while True:
                chunk = fh.read(_CHUNK_BYTES)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes > 0 and total > max_bytes:
                    raise AppUpdateError(f"安装包体积超出安全限制 (>{max_bytes} 字节)")
                hasher.update(chunk)
            if total != file_size:
                raise AppUpdateError("安装包在校验期间大小发生变化，已拒绝执行")
            return hasher.hexdigest().lower()
    except AppUpdateError:
        raise
    except OSError as exc:
        raise AppUpdateError(f"复核安装包失败: {exc}") from exc


def _validate_zip_member_path(raw_name: str, *, is_symlink: bool = False) -> PurePosixPath:
    """Validate a single ZIP member path against ZipSlip, drive roots, UNC paths, and symlinks."""
    if "\x00" in raw_name:
        raise AppUpdateError(f"检测到非法空字节路径 (ZipSlip): {raw_name!r}")
    norm_posix = raw_name.replace("\\", "/")
    if raw_name.startswith(("/", "\\")) or norm_posix.startswith(("/", "//")):
        raise AppUpdateError(f"检测到非法绝对路径 (ZipSlip): {raw_name}")
    win_path = PureWindowsPath(raw_name)
    posix_path = PurePosixPath(norm_posix)
    if (
        _WIN_DRIVE_RE.match(raw_name)
        or win_path.drive
        or win_path.is_absolute()
        or posix_path.is_absolute()
    ):
        raise AppUpdateError(f"检测到非法盘符或绝对路径 (ZipSlip): {raw_name}")
    if (
        any(part == ".." for part in posix_path.parts)
        or any(part == ".." for part in win_path.parts)
        or ".." in norm_posix.split("/")
    ):
        raise AppUpdateError(f"检测到路径穿越 (ZipSlip): {raw_name}")
    if is_symlink:
        raise AppUpdateError(f"拒绝包含符号链接的安装包条目: {raw_name}")
    return posix_path


def _validate_zip_archive(zip_path: Path, *, cancel_check: Callable[[], bool] | None = None) -> None:
    """Verify non-empty size, ZipSlip safety, and full CRC integrity (``testzip()``) on ``zip_path``."""
    try:
        size = zip_path.stat().st_size
    except OSError as exc:
        raise AppUpdateError(f"无法读取安装包文件: {exc}") from exc
    if size <= 0:
        raise AppUpdateError("安装包为空文件 (0 字节)，已拒绝")

    try:
        zf_ctx = zipfile.ZipFile(zip_path, "r")
    except (zipfile.BadZipFile, OSError, EOFError, zlib.error) as exc:
        raise AppUpdateError(f"安装包不是有效的 ZIP 文件: {exc}") from exc

    with zf_ctx as zf:
        infos = zf.infolist()
        if not infos:
            raise AppUpdateError("安装包 ZIP 不包含任何文件条目")
        for info in infos:
            if callable(cancel_check) and cancel_check():
                raise AppUpdateError("已取消更新")
            if not info.filename:
                continue
            _validate_zip_member_path(
                info.filename,
                is_symlink=stat.S_ISLNK(info.external_attr >> 16),
            )
        if callable(cancel_check) and cancel_check():
            raise AppUpdateError("已取消更新")
        try:
            bad_entry = zf.testzip()
        except (zipfile.BadZipFile, zlib.error, RuntimeError, EOFError, OSError) as exc:
            raise AppUpdateError(f"安装包 ZIP 完整性校验失败: {exc}") from exc
        if bad_entry is not None:
            raise AppUpdateError(f"安装包 ZIP 完整性校验失败 (损坏条目: {bad_entry})")


def _safe_extract_zip(zip_path: Path, dest_dir: Path, *, cancel_check: Callable[[], bool] | None = None) -> None:
    """Validate and extract ``zip_path`` into ``dest_dir`` rejecting corrupt ZIPs, ZipSlip, drive roots, and symlinks."""
    _validate_zip_archive(zip_path, cancel_check=cancel_check)
    if dest_dir.exists():
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    base_real = os.path.normcase(os.path.realpath(str(dest_dir)))

    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if callable(cancel_check) and cancel_check():
                    raise AppUpdateError("已取消更新")
                raw_name = info.filename
                if not raw_name:
                    continue
                norm_posix = raw_name.replace("\\", "/")
                posix_path = _validate_zip_member_path(
                    raw_name,
                    is_symlink=stat.S_ISLNK(info.external_attr >> 16),
                )

                target = dest_dir.joinpath(*posix_path.parts)
                target_real = os.path.normcase(os.path.realpath(str(target)))
                try:
                    common = os.path.commonpath([base_real, target_real])
                except ValueError as exc:
                    raise AppUpdateError(f"检测到越界解压路径 (ZipSlip): {raw_name}") from exc
                if common != base_real:
                    raise AppUpdateError(f"检测到越界解压路径 (ZipSlip): {raw_name}")

                if info.is_dir() or norm_posix.endswith("/"):
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src, target.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=_CHUNK_BYTES)
    except Exception:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise


def _run_staged_selfcheck(exe_path: Path, expected_version: str) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            [str(exe_path), "--selfcheck"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_SELFCHECK_TIMEOUT_S,
            creationflags=_CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except subprocess.TimeoutExpired as exc:
        raise AppUpdateError(f"新版本自检超时 ({_SELFCHECK_TIMEOUT_S}s)") from exc
    except OSError as exc:
        raise AppUpdateError(f"无法启动新版本自检: {exc}") from exc

    if proc.returncode != 0:
        err_detail = (proc.stderr or proc.stdout or "").strip()[:300]
        raise AppUpdateError(f"新版本自检失败 (exit={proc.returncode}): {err_detail}")

    out_text = (proc.stdout or "").strip()
    payload: Any = None
    try:
        payload = json.loads(out_text)
    except Exception:
        for line in reversed(out_text.splitlines()):
            line = line.strip()
            if line.startswith("{") and line.endswith("}"):
                try:
                    payload = json.loads(line)
                    break
                except Exception:
                    continue
    if not isinstance(payload, dict):
        raise AppUpdateError(f"新版本自检未返回有效 JSON: {out_text[:200]}")

    got_ver = str(payload.get("version") or "").strip().lstrip("vV")
    want_ver = str(expected_version or "").strip().lstrip("vV")
    if got_ver != want_ver:
        raise AppUpdateError(f"新版本自检版本号不匹配: 期望 {want_ver}，实际 {got_ver or '<empty>'}")
    return payload


def _stage_macos_dmg(
    dmg_path: Path,
    stage_dir: Path,
    *,
    ver: str,
    run_selfcheck: bool,
    cancel_check: Callable[[], bool] | None = None,
    emit: Callable[[int, str], None] | None = None,
) -> Path:
    """Safely mount a verified ``.dmg`` read-only, copy ``COZONE.app``, and detach.

    When ``hdiutil`` is unavailable on the host (e.g. simulated cross-OS environment) and
    ``run_selfcheck`` is False, returns ``dmg_path`` directly for ``.dmg`` handoff mode.
    """
    if callable(cancel_check) and cancel_check():
        raise AppUpdateError("已取消更新")

    mount_dir = stage_dir / "dmg_mount"
    extract_dir = stage_dir / "extracted"
    if extract_dir.exists():
        shutil.rmtree(extract_dir)
    extract_dir.mkdir(parents=True, exist_ok=True)
    if mount_dir.exists():
        shutil.rmtree(mount_dir, ignore_errors=True)
    mount_dir.mkdir(parents=True, exist_ok=True)

    hdiutil_bin = shutil.which("hdiutil") or "/usr/bin/hdiutil"
    mounted = False
    try:
        try:
            proc = subprocess.run(
                [
                    hdiutil_bin,
                    "attach",
                    "-nobrowse",
                    "-readonly",
                    "-noidme",
                    "-mountpoint",
                    str(mount_dir),
                    str(dmg_path),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
        except FileNotFoundError as exc:
            if not run_selfcheck:
                log.info("hdiutil unavailable; staging verified .dmg directly for handoff: %s", dmg_path)
                return dmg_path
            raise AppUpdateError(f"当前环境缺少 hdiutil，无法挂载 DMG 自检: {exc}") from exc
        except subprocess.TimeoutExpired as exc:
            raise AppUpdateError("挂载 DMG 安装镜像超时 (60s)") from exc

        if proc.returncode != 0:
            detail = (proc.stderr or proc.stdout or "").strip()[:300]
            raise AppUpdateError(f"挂载 DMG 安装镜像失败 (exit={proc.returncode}): {detail}")
        mounted = True

        mount_app: Path | None = None
        for candidate_name in ("COZONE.app", "COZONE-Lite.app"):
            cand = mount_dir / candidate_name
            if not cand.is_symlink() and cand.is_dir():
                mount_app = cand
                break
        if mount_app is None:
            raise AppUpdateError("DMG 镜像中缺少有效的 COZONE.app / COZONE-Lite.app 应用包")

        staged_app = extract_dir / mount_app.name
        ditto_bin = shutil.which("ditto") or "/usr/bin/ditto"
        copied = False
        try:
            cp_proc = subprocess.run(
                [ditto_bin, str(mount_app), str(staged_app)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
            )
            if cp_proc.returncode == 0 and staged_app.is_dir():
                copied = True
        except (FileNotFoundError, OSError):
            copied = False

        if not copied:
            if staged_app.exists():
                shutil.rmtree(staged_app)
            shutil.copytree(mount_app, staged_app, symlinks=True)
    finally:
        if mounted:
            try:
                subprocess.run(
                    [hdiutil_bin, "detach", str(mount_dir), "-force"],
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
            except Exception:  # noqa: BLE001
                pass
        shutil.rmtree(mount_dir, ignore_errors=True)

    macos_exe = staged_app / "Contents" / "MacOS" / "COZONE"
    if macos_exe.is_symlink() or not macos_exe.is_file():
        raise AppUpdateError(f"{staged_app.name} 缺少主程序 Contents/MacOS/COZONE")

    app_real = os.path.realpath(str(staged_app))
    exe_real = os.path.realpath(str(macos_exe))
    if os.path.commonpath([app_real, exe_real]) != app_real:
        raise AppUpdateError("检测到越界应用包路径")

    xattr_bin = shutil.which("xattr") or "/usr/bin/xattr"
    try:
        subprocess.run(
            [xattr_bin, "-cr", str(staged_app)],
            capture_output=True,
            timeout=15,
        )
    except Exception:  # noqa: BLE001
        pass

    if run_selfcheck:
        if callable(cancel_check) and cancel_check():
            raise AppUpdateError("已取消更新")
        if callable(emit):
            emit(93, "正在运行新版本自检 (--selfcheck)…")
        _run_staged_selfcheck(macos_exe, ver)

    return staged_app


def download_and_stage_release(
    info: AppReleaseInfo,
    *,
    variant: str | None = None,
    proxy: str | None = None,
    progress_cb: Callable[[int, str, int, int], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    cancel_event: threading.Event | None = None,
    staging_root: Path | None = None,
    fetcher: Callable[..., Any] | None = None,
    run_selfcheck: bool = True,
    allow_downgrade: bool = False,
    current_version: str | None = None,
    sha256_cb: Callable[[str], None] | None = None,
    resume_cb: Callable[[int, int], None] | None = None,
    allow_resume: bool = True,
    sys_platform: str | None = None,
    machine: str | None = None,
) -> Path:
    """Download into ``.part``, strictly verify SHA-256 + platform payload integrity, and stage atomically.

    - Windows: downloads ``COZONE-Setup-win64-v<ver>.exe`` (permanently retiring ``.zip``), verifies
      ``SHA256SUMS-win64.txt`` and the PE executable header before atomic ``os.replace``, and records
      ``(str(staged_path.resolve()), expected_sha256)`` in ``_verified_setups`` for pre-launch TOCTOU verification.
    - macOS: downloads ``COZONE-macos-*.dmg``, verifies ``SHA256SUMS*.txt``, mounts read-only, copies the
      ``.app`` bundle (or returns the verified ``.dmg`` when ``hdiutil`` is unavailable and ``run_selfcheck=False``),
      and runs ``--selfcheck`` when enabled.

    Rejects missing checksum manifests, SHA-256 mismatch, 0-byte files, invalid PE headers, legacy Windows
    ``.zip`` assets, untrusted hosts/repos, and downgrades (unless ``allow_downgrade=True``).
    """
    ver = _normalize_safe_version(info.version, err_prefix="无效的目标版本号")

    cur_ver = str(
        current_version if current_version is not None else (info.current_version or _APP_VERSION)
    ).strip().lstrip("vV")
    if not allow_downgrade and cur_ver and is_downgrade_version(ver, cur_ver):
        raise AppUpdateError(f"拒绝降级安装：目标版本 v{ver} 低于当前版本 v{cur_ver}")

    def _is_cancelled() -> bool:
        return bool(
            (cancel_event is not None and cancel_event.is_set())
            or (callable(cancel_check) and cancel_check())
        )

    def _check_cancel() -> None:
        if _is_cancelled():
            raise AppUpdateError("已取消更新")

    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    is_darwin = plat == "darwin"
    arch = normalize_macos_arch(machine) if is_darwin else "win64"

    if is_darwin:
        chosen = str(variant or "full").strip().lower()
        if chosen == "lite" and not info.lite_asset_url and info.full_asset_url:
            log.info("Release v%s has no lite asset; upgrading to full build", ver)
            chosen = "full"
        if chosen == "lite":
            asset_url = info.lite_asset_url
            default_name = f"COZONE-macos-{arch}-lite-v{ver}.dmg"
            asset_name = info.lite_asset_name or default_name
            asset_size = int(info.lite_asset_size or 0)
        else:
            chosen = "full"
            asset_url = info.full_asset_url
            default_name = f"COZONE-macos-{arch}-v{ver}.dmg"
            asset_name = info.full_asset_name or default_name
            asset_size = int(info.full_asset_size or 0)

        if not asset_url:
            raise AppUpdateError(f"当前发布缺少 {chosen} 版本安装包")
        _validate_url(asset_url)

        safe_name = os.path.basename(asset_name.replace("\\", "/"))
        if not _SAFE_FILENAME_RE.fullmatch(safe_name) or not safe_name.lower().endswith(".dmg"):
            raise AppUpdateError(f"安装包文件名非法: {asset_name!r}")

        sha_url = str(info.sha256_url or "").strip()
        if not sha_url:
            raise AppUpdateError(f"发布缺少 SHA256SUMS-macos-{arch}.txt 校验清单，已拒绝未经校验的安装包")
        _validate_url(sha_url)
    else:
        if str(variant or "").strip().lower() == "lite":
            log.info("Windows release v%s uses the unified Setup EXE; upgrading to full build", ver)
        asset_url = str(info.full_asset_url or "").strip()
        asset_name = str(info.full_asset_name or "").strip()
        asset_size = int(info.full_asset_size or 0)
        if not asset_url:
            raise AppUpdateError("当前发布缺少 Windows 安装包")
        _validate_url(asset_url)

        sha_url = str(info.sha256_url or "").strip()
        if not sha_url:
            raise AppUpdateError(f"发布缺少 {_WIN_SUMS} 校验清单，已拒绝未经校验的安装包")
        _validate_url(sha_url)
        _check_setup_source(info)

        safe_name = os.path.basename(asset_name.replace("\\", "/"))
        if (
            not _SAFE_FILENAME_RE.fullmatch(safe_name)
            or not safe_name.lower().endswith(".exe")
            or not _WIN_SETUP_RE.fullmatch(safe_name)
        ):
            raise AppUpdateError(f"安装包文件名非法（仅允许官方 Windows EXE 安装程序）: {asset_name!r}")
        if asset_size > _MAX_SETUP_BYTES:
            raise AppUpdateError(f"安装包体积超出安全限制: {asset_size} 字节")

    def _emit(pct: int, msg: str, done_b: int = 0, total_b: int = 0) -> None:
        if callable(progress_cb):
            progress_cb(max(0, min(100, int(pct))), msg, int(done_b), int(total_b))

    _check_cancel()
    root = Path(staging_root) if staging_root is not None else _default_staging_root()
    stage_dir = root / f"v{ver}"
    stage_dir.mkdir(parents=True, exist_ok=True)

    _emit(2, "正在下载 SHA256SUMS 校验清单…", 0, 0)
    sha_path = stage_dir / (_WIN_SUMS if not is_darwin else "SHA256SUMS.txt")
    _download_to_file(
        sha_url,
        sha_path,
        proxy=proxy,
        timeout=20.0,
        fetcher=fetcher,
        cancel_check=_is_cancelled,
        allow_empty=False,
    )
    sums = _parse_sha256sums(sha_path.read_text(encoding="utf-8", errors="replace"))
    expected_sha256 = (sums.get(safe_name) or sums.get(safe_name.lower()) or "").strip().lower()
    if not expected_sha256:
        raise AppUpdateError(f"SHA256SUMS 校验清单中未找到 {safe_name} 的校验值")
    if info.expected_sha256:
        hint_sha = str(info.expected_sha256).strip().lower()
        if not _SHA256_HEX_RE.fullmatch(hint_sha):
            raise AppUpdateError("发布资产摘要格式无效")
        if hint_sha != expected_sha256:
            raise AppUpdateError("SHA256SUMS 校验清单与发布资产摘要不一致，已拒绝安装")
    if callable(sha256_cb):
        try:
            sha256_cb(expected_sha256)
        except Exception:  # noqa: BLE001
            pass

    _check_cancel()
    archive_path = stage_dir / safe_name
    part_path = archive_path.with_name(archive_path.name + ".part")
    if not allow_resume:
        _remove_part_files(part_path)

    resumed_state = [0]

    def _on_resume(offset_b: int, total_b: int) -> None:
        resumed_state[0] = int(offset_b)
        if callable(resume_cb):
            try:
                resume_cb(int(offset_b), int(total_b))
            except Exception:  # noqa: BLE001
                pass

    initial_part_bytes = inspect_partial_download(info, staging_root=root) if allow_resume else 0
    if initial_part_bytes > 0:
        init_pct = 5 + int(75 * initial_part_bytes / asset_size) if asset_size > 0 else 5
        _emit(min(80, init_pct), f"正在续传 {safe_name}…", initial_part_bytes, asset_size)
    else:
        _emit(5, f"正在下载 {safe_name}…", 0, asset_size)

    def _on_chunk(done_b: int, total_b: int) -> None:
        pct = 5 + int(75 * done_b / total_b) if total_b > 0 else 40
        verb = "正在续传" if resumed_state[0] > 0 else "正在下载"
        _emit(min(80, pct), f"{verb} {safe_name}…", done_b, total_b)

    actual_sha256, bytes_written = _download_to_part(
        asset_url,
        part_path,
        proxy=proxy,
        timeout=60.0,
        expected_size=asset_size,
        expected_sha256=expected_sha256,
        max_bytes=0 if is_darwin else _MAX_SETUP_BYTES,
        fetcher=fetcher,
        cancel_check=_is_cancelled,
        on_chunk=_on_chunk,
        on_resume=_on_resume,
        allow_resume=allow_resume,
    )

    try:
        _check_cancel()
        if bytes_written <= 0 or not part_path.is_file() or part_path.stat().st_size <= 0:
            raise AppUpdateError("下载的安装包为空文件 (0 字节)，已拒绝")

        _emit(82, "正在校验 SHA-256…", bytes_written, asset_size or bytes_written)
        if actual_sha256.lower() != expected_sha256.lower():
            raise AppUpdateError(
                f"SHA-256 校验失败: 期望 {expected_sha256[:16]}…，实际 {actual_sha256[:16]}…"
            )

        if not is_darwin:
            _emit(90, "正在校验安装程序文件头…", bytes_written, asset_size or bytes_written)
            disk_sha = _sha256_and_validate_pe_file(part_path, max_bytes=_MAX_SETUP_BYTES)
            if disk_sha.lower() != expected_sha256.lower():
                raise AppUpdateError(
                    f"SHA-256 校验失败: 期望 {expected_sha256[:16]}…，实际 {disk_sha[:16]}…"
                )

        _check_cancel()
        os.replace(part_path, archive_path)
        _remove_part_files(part_path)
    except Exception:
        _remove_part_files(part_path)
        raise

    _check_cancel()
    if is_darwin:
        _emit(86, "正在挂载并校验 DMG 应用包…", 0, 0)
        staged_target = _stage_macos_dmg(
            archive_path,
            stage_dir,
            ver=ver,
            run_selfcheck=run_selfcheck,
            cancel_check=_is_cancelled,
            emit=lambda p, m: _emit(p, m, 0, 0),
        )
        _emit(100, f"v{ver} 已就绪，准备应用更新", 0, 0)
        return staged_target

    _record_verified_setup(archive_path, expected_sha256)
    _emit(100, f"v{ver} 安装程序已就绪，准备启动安装", bytes_written, asset_size or bytes_written)
    return archive_path


# ====================================================================== apply staged update & macOS DMG handoff


def handoff_macos_dmg(dmg_path: Path, *, dry_run: bool = False) -> dict[str, Any]:
    """Safely hand off a verified ``.dmg`` disk image to macOS Finder (``/usr/bin/open``)."""
    dmg = Path(dmg_path)
    if dmg.is_symlink() or not dmg.is_file() or not dmg.name.lower().endswith(".dmg"):
        raise AppUpdateError(f"无效的 DMG 安装镜像路径：{dmg}")
    opened = False
    if not dry_run:
        try:
            subprocess.Popen(
                ["/usr/bin/open", str(dmg)],
                close_fds=True,
                start_new_session=True,
            )
            opened = True
        except OSError as exc:
            raise AppUpdateError(f"无法打开 DMG 安装镜像: {exc}") from exc
    return {
        "mode": "dmg_handoff",
        "dmg_path": str(dmg),
        "opened": opened,
    }


def _ps_quote(value: str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def _is_standard_install(current_exe: Path | None) -> bool:
    if current_exe is None:
        return True
    try:
        resolved = current_exe.resolve()
    except OSError:
        resolved = current_exe
    if resolved.name.lower() != "cozone.exe":
        return True
    local_appdata = _desktop.real_local_appdata()
    if local_appdata:
        programs_dir = os.path.normcase(os.path.realpath(str(Path(local_appdata) / "Programs")))
        parent = resolved.parent
        grand = parent.parent
        great = grand.parent
        if (
            parent.name.lower() == "cozone"
            and grand.name.lower().startswith("cozone-v")
            and os.path.normcase(os.path.realpath(str(great))) == programs_dir
        ):
            return True
    return False


def _resolve_macos_target_app(
    current_exe: Path | str | None,
    *,
    default_bundle: str = "COZONE.app",
) -> str:
    if current_exe is not None:
        raw = str(current_exe).replace("\\", "/").strip()
        if raw:
            p = PurePosixPath(raw)
            if p.name.lower().endswith(".app"):
                return str(p)
            for parent in p.parents:
                if parent.name.lower().endswith(".app"):
                    return str(parent)
    return f"/Applications/{default_bundle}"


def _build_macos_sh(
    *,
    wait_pid: int,
    source_path: str,
    is_dmg: bool,
    target_app: str,
) -> str:
    backup_app = f"{target_app}._bak"
    q_src = shlex.quote(source_path)
    q_target = shlex.quote(target_app)
    q_backup = shlex.quote(backup_app)
    target_parent = str(PurePosixPath(target_app).parent)
    q_parent = shlex.quote(target_parent)

    lines = [
        "#!/bin/bash",
        "set -euo pipefail",
        f"TARGET_PID={int(wait_pid)}",
        f"SOURCE_PATH={q_src}",
        f"TARGET_APP={q_target}",
        f"BACKUP_APP={q_backup}",
        f"TARGET_PARENT={q_parent}",
        "for _ in $(seq 1 80); do",
        '    if ! kill -0 "$TARGET_PID" 2>/dev/null; then break; fi',
        "    sleep 0.3",
        "done",
        'if [ ! -w "$TARGET_PARENT" ]; then',
    ]
    if is_dmg:
        lines.append('    /usr/bin/open "$SOURCE_PATH"')
    else:
        lines.append('    /usr/bin/open -R "$SOURCE_PATH"')
    lines.extend(
        [
            "    exit 0",
            "fi",
        ]
    )

    if is_dmg:
        lines.extend(
            [
                'MNT_DIR=$(/usr/bin/mktemp -d "${TMPDIR:-/tmp}/cozone_dmg.XXXXXX")',
                'cleanup() { /usr/bin/hdiutil detach "$MNT_DIR" -force >/dev/null 2>&1 || true; rm -rf "$MNT_DIR" || true; }',
                "trap cleanup EXIT",
                '/usr/bin/hdiutil attach -nobrowse -readonly -noidme -mountpoint "$MNT_DIR" "$SOURCE_PATH" >/dev/null',
                'if [ -d "$MNT_DIR/COZONE.app" ]; then',
                '    APP_SRC="$MNT_DIR/COZONE.app"',
                'elif [ -d "$MNT_DIR/COZONE-Lite.app" ]; then',
                '    APP_SRC="$MNT_DIR/COZONE-Lite.app"',
                "else",
                "    exit 1",
                "fi",
            ]
        )
    else:
        lines.append('APP_SRC="$SOURCE_PATH"')

    lines.extend(
        [
            'rm -rf "$BACKUP_APP" 2>/dev/null || true',
            "MOVED_OLD=0",
            'if [ -d "$TARGET_APP" ]; then',
            '    mv "$TARGET_APP" "$BACKUP_APP"',
            "    MOVED_OLD=1",
            "fi",
            'if ! /usr/bin/ditto "$APP_SRC" "$TARGET_APP"; then',
            '    if [ "$MOVED_OLD" -eq 1 ] && [ ! -d "$TARGET_APP" ] && [ -d "$BACKUP_APP" ]; then',
            '        mv "$BACKUP_APP" "$TARGET_APP"',
            "    fi",
            "    exit 1",
            "fi",
            'rm -rf "$BACKUP_APP" 2>/dev/null || true',
            '/usr/bin/xattr -cr "$TARGET_APP" >/dev/null 2>&1 || true',
            '/usr/bin/open "$TARGET_APP"',
            "",
        ]
    )
    return "\n".join(lines)


def _safe_preserved_relpath(raw: str) -> Path | None:
    rel = str(raw or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or _WIN_DRIVE_RE.match(rel):
        return None
    parts = PurePosixPath(rel).parts
    if not parts or any(p in ("", ".", "..") for p in parts):
        return None
    return Path(*parts)


def _copy_preserved_files(
    src_root: Path,
    dst_root: Path,
    preserved_files: Iterable[str],
    *,
    overwrite: bool = True,
) -> list[str]:
    copied: list[str] = []
    for raw_rel in preserved_files:
        rel_p = _safe_preserved_relpath(raw_rel)
        if rel_p is None:
            continue
        src_file = src_root / rel_p
        if src_file.is_symlink() or not src_file.is_file():
            continue
        dst_file = dst_root / rel_p
        if not overwrite and dst_file.exists():
            continue
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied.append(rel_p.as_posix())
    return copied


def transactional_swap_install_dir(
    staged_dir: Path,
    target_dir: Path,
    *,
    preserved_files: Iterable[str] = PRESERVED_INSTALL_CUSTOM_FILES,
    timestamp: str | None = None,
    post_deploy_hook: Callable[[Path], None] | None = None,
) -> dict[str, Any]:
    """Transactionally swap ``target_dir`` with ``staged_dir`` via ``.rollback-<ts>``.

    - Moves existing ``target_dir`` to ``<target_dir>.rollback-<ts>`` before deploying.
    - Preserves whitelisted custom files (e.g. ``aggregation_sources.json``) from the
      prior install directory without touching ``%APPDATA%\\COZONE``.
    - On ANY file/DLL lock or mid-swap error, removes any partial deployment and
      automatically rolls back ``.rollback-<ts>`` 100% intact.
    """
    staged = Path(staged_dir).resolve()
    target = Path(target_dir).resolve()
    if not staged.is_dir() or staged.is_symlink() or not (staged / "COZONE.exe").is_file():
        raise AppUpdateError(f"更新暂存目录无效或缺少主程序：{staged}")

    ts = re.sub(r"[^0-9A-Za-z_-]", "", str(timestamp or time.strftime("%Y%m%d%H%M%S"))) or "0"
    target.parent.mkdir(parents=True, exist_ok=True)
    rollback_dir = target.parent / f"{target.name}.rollback-{ts}"
    suffix = 1
    while rollback_dir.exists():
        rollback_dir = target.parent / f"{target.name}.rollback-{ts}-{suffix}"
        suffix += 1

    moved_old = False
    preserved_copied: list[str] = []

    if target.exists():
        try:
            os.replace(str(target), str(rollback_dir))
            moved_old = True
        except OSError as exc:
            raise AppUpdateError(f"安装目录文件被占用，已中止更新并保留原版本: {exc}") from exc

    try:
        shutil.copytree(staged, target)

        if moved_old:
            preserved_copied.extend(_copy_preserved_files(rollback_dir, target, preserved_files, overwrite=True))

        exe_file = target / "COZONE.exe"
        if exe_file.is_symlink() or not exe_file.is_file():
            raise AppUpdateError("新版本部署不完整：缺少主程序 COZONE.exe")

        if callable(post_deploy_hook):
            post_deploy_hook(target)
    except Exception as exc:  # noqa: BLE001
        if moved_old and rollback_dir.exists():
            try:
                if target.exists():
                    shutil.rmtree(target)
                os.replace(str(rollback_dir), str(target))
            except OSError as rb_exc:
                raise AppUpdateError(
                    f"应用更新失败 ({exc})，且回滚 {rollback_dir} 失败: {rb_exc}"
                ) from exc
            raise AppUpdateError(f"应用更新失败，已自动回滚至原版本: {exc}") from exc
        if target.exists():
            shutil.rmtree(target, ignore_errors=True)
        if isinstance(exc, AppUpdateError):
            raise
        raise AppUpdateError(f"部署新版本失败: {exc}") from exc

    if moved_old and rollback_dir.exists():
        shutil.rmtree(rollback_dir, ignore_errors=True)

    return {
        "target_dir": str(target),
        "rollback_dir": str(rollback_dir),
        "preserved_files": preserved_copied,
        "rolled_back": False,
    }


def _shortcut_ps_header(*, desktop: Path | None, default_dir: Path | None, previous_exe: Path | None, args: str) -> str:
    """Literal shortcut inputs + the PowerShell twin of ``desktop_shortcut.plan_shortcut``."""
    return (
        f"$ShortcutDesktop = {_ps_quote(str(desktop) if desktop else '')}\r\n"
        f"$ShortcutDefaultDir = {_ps_quote(str(default_dir) if default_dir else '')}\r\n"
        f"$ShortcutPreviousExe = {_ps_quote(str(previous_exe) if previous_exe else '')}\r\n"
        f"$ShortcutArgs = {_ps_quote(args or '')}\r\n"
        + _desktop.PS_ENSURE_FUNCTION
    )


_PS_SHORTCUT_CALL = (
    "if (-not $SkipShortcuts) {\r\n"
    "    try {\r\n"
    "        $deskDir = if ($DesktopDir) { $DesktopDir } else { $ShortcutDesktop }\r\n"
    "        $null = Set-CozoneShortcut $deskDir $TargetExe $TargetDir $ShortcutPreviousExe $ShortcutDefaultDir $ShortcutArgs\r\n"
    "    } catch {}\r\n"
    "}\r\n"
)


def _build_standard_ps1(
    *,
    wait_pid: int,
    target_dir: Path,
    target_exe: Path,
    version: str,
    previous_exe: Path | None = None,
    desktop: Path | None = None,
    default_dir: Path | None = None,
    shortcut_args: str = "",
) -> str:
    q_dir = _ps_quote(str(target_dir))
    q_exe = _ps_quote(str(target_exe))
    q_ver = _ps_quote(version)
    return (
        "param(\r\n"
        "    [switch]$SkipLaunch,\r\n"
        "    [switch]$SkipShortcuts,\r\n"
        "    [string]$DesktopDir = '',\r\n"
        "    [int]$WaitSeconds = 25\r\n"
        ")\r\n"
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$TargetPid = {int(wait_pid)}\r\n"
        f"$TargetDir = {q_dir}\r\n"
        f"$TargetExe = {q_exe}\r\n"
        f"$Version = {q_ver}\r\n"
        + _shortcut_ps_header(desktop=desktop, default_dir=default_dir, previous_exe=previous_exe, args=shortcut_args)
        +
        "$deadline = (Get-Date).AddSeconds($WaitSeconds)\r\n"
        "while ((Get-Date) -lt $deadline) {\r\n"
        "    if (-not (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)) { break }\r\n"
        "    Start-Sleep -Milliseconds 300\r\n"
        "}\r\n"
        + _PS_SHORTCUT_CALL
        + "try {\r\n"
        "    Push-Location -LiteralPath $TargetDir\r\n"
        "    try {\r\n"
        "        & compact.exe /c /s /exe:LZX | Out-Null\r\n"
        "    } finally {\r\n"
        "        Pop-Location\r\n"
        "    }\r\n"
        "} catch {}\r\n"
        "if (-not $SkipLaunch) {\r\n"
        "    Start-Process -FilePath $TargetExe -WorkingDirectory $TargetDir\r\n"
        "}\r\n"
    )


def _build_portable_ps1(
    *,
    wait_pid: int,
    staged_dir: Path,
    target_dir: Path,
    target_exe: Path,
    timestamp: str | None = None,
    preserved_files: Iterable[str] = PRESERVED_INSTALL_CUSTOM_FILES,
    desktop: Path | None = None,
    default_dir: Path | None = None,
    shortcut_args: str = "",
) -> str:
    ts = re.sub(r"[^0-9A-Za-z_-]", "", str(timestamp or time.strftime("%Y%m%d%H%M%S"))) or "0"
    rollback_dir = target_dir.parent / f"{target_dir.name}.rollback-{ts}"
    legacy_bak_dir = target_dir.parent / f"{target_dir.name}._bak"
    q_staged = _ps_quote(str(staged_dir))
    q_target = _ps_quote(str(target_dir))
    q_rollback = _ps_quote(str(rollback_dir))
    q_legacy_bak = _ps_quote(str(legacy_bak_dir))
    q_exe = _ps_quote(str(target_exe))
    safe_preserved = [
        _ps_quote(str(p).replace("/", "\\"))
        for raw in preserved_files
        if (p := _safe_preserved_relpath(raw)) is not None
    ]
    preserved_literal = "@(" + ", ".join(safe_preserved) + ")"
    return (
        "param(\r\n"
        "    [switch]$SkipLaunch,\r\n"
        "    [switch]$SkipShortcuts,\r\n"
        "    [int]$WaitSeconds = 25,\r\n"
        "    [int]$RetryAttempts = 8,\r\n"
        "    [int]$RetryDelayMs = 400,\r\n"
        "    [string]$DesktopDir = ''\r\n"
        ")\r\n"
        "$ErrorActionPreference = 'Stop'\r\n"
        f"$TargetPid = {int(wait_pid)}\r\n"
        f"$StagedDir = {q_staged}\r\n"
        f"$TargetDir = {q_target}\r\n"
        f"$RollbackDir = {q_rollback}\r\n"
        f"$LegacyBakDir = {q_legacy_bak}\r\n"
        f"$TargetExe = {q_exe}\r\n"
        f"$PreservedFiles = {preserved_literal}\r\n"
        + _shortcut_ps_header(desktop=desktop, default_dir=default_dir, previous_exe=target_exe, args=shortcut_args)
        +
        "$deadline = (Get-Date).AddSeconds($WaitSeconds)\r\n"
        "while ((Get-Date) -lt $deadline) {\r\n"
        "    if (-not (Get-Process -Id $TargetPid -ErrorAction SilentlyContinue)) { break }\r\n"
        "    Start-Sleep -Milliseconds 300\r\n"
        "}\r\n"
        "if (Test-Path -LiteralPath $LegacyBakDir) {\r\n"
        "    Remove-Item -LiteralPath $LegacyBakDir -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "}\r\n"
        "if (Test-Path -LiteralPath $RollbackDir) {\r\n"
        "    Remove-Item -LiteralPath $RollbackDir -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "}\r\n"
        "$movedOld = $false\r\n"
        "try {\r\n"
        "    if (-not (Test-Path -LiteralPath $StagedDir -PathType Container)) {\r\n"
        "        throw \"Staged directory not found: $StagedDir\"\r\n"
        "    }\r\n"
        "    if (Test-Path -LiteralPath $TargetDir) {\r\n"
        "        $moveErr = $null\r\n"
        "        for ($attempt = 0; $attempt -lt $RetryAttempts; $attempt++) {\r\n"
        "            try {\r\n"
        "                [System.IO.Directory]::Move($TargetDir, $RollbackDir)\r\n"
        "                $movedOld = $true\r\n"
        "                $moveErr = $null\r\n"
        "                break\r\n"
        "            } catch {\r\n"
        "                $moveErr = $_\r\n"
        "                if ($attempt -lt ($RetryAttempts - 1)) {\r\n"
        "                    Start-Sleep -Milliseconds $RetryDelayMs\r\n"
        "                }\r\n"
        "            }\r\n"
        "        }\r\n"
        "        if (-not $movedOld) {\r\n"
        "            if ($null -ne $moveErr) { throw $moveErr }\r\n"
        "            throw \"Failed to move $TargetDir to $RollbackDir\"\r\n"
        "        }\r\n"
        "    }\r\n"
        "    $sameVolume = [IO.Path]::GetPathRoot($StagedDir) -ieq [IO.Path]::GetPathRoot($TargetDir)\r\n"
        "    if ($sameVolume) {\r\n"
        "        [System.IO.Directory]::Move($StagedDir, $TargetDir)\r\n"
        "    } else {\r\n"
        "        Copy-Item -LiteralPath $StagedDir -Destination $TargetDir -Recurse -Force\r\n"
        "    }\r\n"
        "    if ($movedOld -and (Test-Path -LiteralPath $RollbackDir)) {\r\n"
        "        foreach ($rel in $PreservedFiles) {\r\n"
        "            $srcFile = Join-Path $RollbackDir $rel\r\n"
        "            if (Test-Path -LiteralPath $srcFile -PathType Leaf) {\r\n"
        "                $item = Get-Item -LiteralPath $srcFile -Force\r\n"
        "                if (($item.Attributes -band [IO.FileAttributes]::ReparsePoint) -eq 0) {\r\n"
        "                    $dstFile = Join-Path $TargetDir $rel\r\n"
        "                    $dstParent = Split-Path -Parent $dstFile\r\n"
        "                    if ($dstParent -and (-not (Test-Path -LiteralPath $dstParent))) {\r\n"
        "                        New-Item -ItemType Directory -Path $dstParent -Force | Out-Null\r\n"
        "                    }\r\n"
        "                    Copy-Item -LiteralPath $srcFile -Destination $dstFile -Force\r\n"
        "                }\r\n"
        "            }\r\n"
        "        }\r\n"
        "    }\r\n"
        "    if (-not (Test-Path -LiteralPath $TargetExe -PathType Leaf)) {\r\n"
        "        throw \"Deployed target missing executable: $TargetExe\"\r\n"
        "    }\r\n"
        "} catch {\r\n"
        "    $origErr = $_\r\n"
        "    if ($movedOld -and (Test-Path -LiteralPath $RollbackDir)) {\r\n"
        "        if (Test-Path -LiteralPath $TargetDir) {\r\n"
        "            Remove-Item -LiteralPath $TargetDir -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "        }\r\n"
        "        for ($rb = 0; $rb -lt $RetryAttempts; $rb++) {\r\n"
        "            try {\r\n"
        "                [System.IO.Directory]::Move($RollbackDir, $TargetDir)\r\n"
        "                break\r\n"
        "            } catch {\r\n"
        "                if ($rb -lt ($RetryAttempts - 1)) {\r\n"
        "                    Start-Sleep -Milliseconds $RetryDelayMs\r\n"
        "                }\r\n"
        "            }\r\n"
        "        }\r\n"
        "    }\r\n"
        "    throw $origErr\r\n"
        "}\r\n"
        "if (Test-Path -LiteralPath $RollbackDir) {\r\n"
        "    Remove-Item -LiteralPath $RollbackDir -Recurse -Force -ErrorAction SilentlyContinue\r\n"
        "}\r\n"
        + _PS_SHORTCUT_CALL
        + "if (-not $SkipLaunch) {\r\n"
        "    Start-Process -FilePath $TargetExe -WorkingDirectory $TargetDir\r\n"
        "}\r\n"
    )


def _shortcut_args() -> str:
    """Started from the external test launcher: the desktop shortcut keeps that profile."""
    return "--test-profile" if os.environ.get("OG_EXTERNAL_TEST_PROFILE") == "1" else ""


def planned_update_target(
    version: str,
    *,
    current_exe: Path | None = None,
    sys_platform: str | None = None,
    setup: bool = False,
    install_dir: Path | None = None,
) -> dict[str, str]:
    """Where ``apply_staged_update`` will put ``version`` (no side effects), for the update dialog."""
    ver = str(version or "").strip().lstrip("vV")
    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    cur = _resolve_current_exe(current_exe, resolve=False)
    if plat == "darwin":
        target_app = _resolve_macos_target_app(cur)
        return {"mode": "macos", "target_dir": target_app, "target_exe": target_app}
    if install_dir is not None:
        target_dir = Path(install_dir).resolve()
        mode = "setup" if setup else "portable"
        return {"mode": mode, "target_dir": str(target_dir), "target_exe": str(target_dir / "COZONE.exe")}
    if setup:
        if _is_standard_install(cur):
            default_dir = _desktop.default_install_dir()
            target_dir = (
                default_dir
                if default_dir is not None
                else Path(tempfile.gettempdir()) / "Programs" / "COZONE"
            )
        else:
            assert cur is not None
            try:
                target_dir = cur.resolve().parent
            except OSError:
                target_dir = cur.parent
        return {"mode": "setup", "target_dir": str(target_dir), "target_exe": str(target_dir / "COZONE.exe")}
    if _is_standard_install(cur):
        local_appdata = _desktop.real_local_appdata() or Path(tempfile.gettempdir())
        target_dir = local_appdata / "Programs" / f"COZONE-v{ver}" / "COZONE"
        mode = "standard"
    else:
        assert cur is not None
        target_dir = cur.resolve().parent
        mode = "portable"
    return {"mode": mode, "target_dir": str(target_dir), "target_exe": str(target_dir / "COZONE.exe")}


def use_gui_installer(sys_platform: str | None = None) -> bool:
    """Windows packaged builds install through the visible installer window (``--apply-update``)."""
    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    if plat != "win32" or os.environ.get("COZONE_GUI_INSTALLER") == "0":
        return False
    return bool(getattr(sys, "frozen", False)) or os.environ.get("COZONE_GUI_INSTALLER") == "1"


def prepare_gui_install(
    staged_cozone_dir: Path,
    *,
    version: str,
    current_exe: Path | None = None,
    pid: int | None = None,
    create_shortcut: bool = True,
    theme: str = "",
) -> Path:
    """Write the install plan beside the staged copy; return its path (no files are replaced here)."""
    from .update_install import InstallPlan, validate_plan, write_plan

    ver = _normalize_safe_version(version)
    staged = Path(staged_cozone_dir).resolve()
    if not staged.is_dir() or not (staged / "COZONE.exe").is_file():
        raise AppUpdateError(f"更新暂存目录无效或缺少主程序：{staged}，请重新下载更新")
    cur = _resolve_current_exe(current_exe, resolve=True)
    target = planned_update_target(ver, current_exe=cur, sys_platform="win32")
    desk = _desktop.desktop_dir()
    plan = InstallPlan(
        version=ver,
        staged_dir=str(staged),
        target_dir=str(target["target_dir"]),
        mode=str(target["mode"]),
        previous_exe=str(cur) if cur is not None else "",
        wait_pid=int(pid) if pid is not None else os.getpid(),
        preserved_files=list(PRESERVED_INSTALL_CUSTOM_FILES),
        create_shortcut=bool(create_shortcut),
        shortcut_args=_shortcut_args(),
        desktop_dir=str(desk) if desk is not None else "",
        theme=str(theme or ""),
    )
    try:
        validate_plan(plan)
    except Exception as exc:  # noqa: BLE001 - reported to the dialog as an update error
        raise AppUpdateError(str(exc)) from exc
    # The staged folder sits two levels below the version folder: <root>/v<ver>/extracted/COZONE
    return write_plan(plan, staged.parent.parent if staged.parent.name == "extracted" else staged.parent)


def start_gui_installer(
    plan_path: Path,
    *,
    run_drain_hooks: bool = True,
    drain_timeout_s: float = 3.0,
) -> subprocess.Popen:
    """Start the staged program's installer window for ``plan_path`` after running pre-update drain hooks."""
    from .update_install import load_plan

    plan = load_plan(Path(plan_path))
    exe = Path(plan.staged_dir) / "COZONE.exe"
    if run_drain_hooks:
        run_pre_update_drain_hooks(timeout_s=drain_timeout_s)
    flags = (_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    try:
        return subprocess.Popen(
            [str(exe), "--apply-update", str(Path(plan_path).resolve())],
            cwd=str(exe.parent),
            creationflags=flags,
            close_fds=True,
        )
    except OSError as exc:
        raise AppUpdateError(f"无法启动安装程序: {exc}") from exc


def installer_ready(plan_path: Path) -> bool:
    from .update_install import READY_NAME

    return (Path(plan_path).parent / READY_NAME).is_file()


def cleanup_staging_leftovers(staging_root: Path | None = None, *, keep_exe: Path | None = None) -> int:
    """Remove finished update downloads/staging folders (never the folder of a running program)."""
    root = Path(staging_root) if staging_root is not None else _default_staging_root()
    if not root.is_dir():
        return 0
    keep = Path(keep_exe).resolve() if keep_exe is not None else (
        Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
    )
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_symlink():
                continue
            if child.is_dir() and child.name.startswith("v"):
                if keep is not None:
                    try:
                        keep.relative_to(child.resolve())
                        continue
                    except ValueError:
                        pass
                keep_parts = [p for p in child.glob("*.part") if _is_resumable_part(p)]
                if keep_parts:
                    # An interrupted download survives restarts so it can resume; drop everything else.
                    keep_names = {p.name for p in keep_parts} | {_part_meta_path(p).name for p in keep_parts}
                    for entry in list(child.iterdir()):
                        if entry.name in keep_names:
                            continue
                        if entry.is_dir() and not entry.is_symlink():
                            shutil.rmtree(entry, ignore_errors=True)
                        else:
                            entry.unlink(missing_ok=True)
                    continue
                shutil.rmtree(child, ignore_errors=True)
                removed += 0 if child.exists() else 1
            elif child.is_file() and child.name.endswith(".part.meta"):
                child.unlink()
            elif child.is_file() and (
                (child.name.startswith("apply_update_v") and child.suffix in (".ps1", ".sh"))
                or child.suffix == ".part"
            ):
                child.unlink()
                removed += 1
        except OSError:
            continue
    _prune_verified_setups()
    return removed


def build_inno_setup_args(
    installer_path: Path,
    target_dir: Path,
    *,
    wait_pid: int | None = None,
    create_shortcut: bool = True,
) -> list[str]:
    """Build the Inno Setup silent in-place upgrade argv for a verified Windows Setup EXE."""
    pid_val = int(wait_pid) if wait_pid is not None else os.getpid()
    dir_text = str(target_dir)
    if any(ch in dir_text for ch in ("\r", "\n", "\x00")):
        raise AppUpdateError("安装目录包含非法控制字符")
    return [
        str(installer_path),
        "/CURRENTUSER",
        "/SILENT",
        "/SP-",
        "/NOCANCEL",
        "/CLOSEAPPLICATIONS",
        "/UPDATE",
        f"/WAITPID={pid_val}",
        f"/DIR={dir_text}",
        "/TASKS=desktopicon" if create_shortcut else "/MERGETASKS=!desktopicon",
    ]


def _invoke_launcher(
    launcher: Callable[..., Any],
    cmd: list[str],
    *,
    cwd: str,
    creationflags: int,
) -> Any:
    try:
        return launcher(cmd, cwd=cwd, creationflags=creationflags, close_fds=True)
    except TypeError:
        try:
            return launcher(cmd, creationflags=creationflags)
        except TypeError:
            return launcher(cmd)


def apply_staged_update(
    staged_path: Path,
    *,
    version: str,
    current_exe: Path | None = None,
    pid: int | None = None,
    dry_run: bool = False,
    sys_platform: str | None = None,
    create_shortcut: bool = True,
    expected_sha256: str | None = None,
    install_dir: Path | None = None,
    launcher: Callable[..., Any] | None = None,
    run_drain_hooks: bool = True,
    drain_timeout_s: float = 3.0,
) -> dict[str, Any]:
    """Apply a verified staged update (Windows Setup EXE, legacy directory swap, or macOS DMG/app).

    - Windows ``.exe`` setup: re-verifies file existence, non-symlink status, PE header, and SHA-256
      against ``_verified_setups`` (or explicit ``expected_sha256``) right before launch to block
      TOCTOU tampering, then starts Inno Setup detached with ``/CURRENTUSER /SILENT /SP- /NOCANCEL
      /CLOSEAPPLICATIONS /UPDATE /WAITPID=<pid> /DIR=<target_dir>`` and shortcut task flags.
    - Windows staged directory: preserves transactional swap + PowerShell helper script compatibility.
    - macOS: generates and launches the ``.sh`` helper for ``.app`` or ``.dmg``.
    """
    ver = _normalize_safe_version(version)

    wait_pid = int(pid) if pid is not None else os.getpid()
    plat = str(sys_platform if sys_platform is not None else sys.platform).strip().lower()
    raw_staged = Path(staged_path)
    if raw_staged.is_symlink():
        raise AppUpdateError(f"拒绝使用符号链接作为更新安装包：{raw_staged}")
    staged = raw_staged.resolve()

    if plat == "darwin":
        is_dmg = staged.is_file() and not staged.is_symlink() and staged.name.lower().endswith(".dmg")
        is_app = (
            staged.is_dir()
            and not staged.is_symlink()
            and staged.name.lower().endswith(".app")
            and (staged / "Contents" / "MacOS" / "COZONE").is_file()
        )
        if not (is_dmg or is_app):
            raise AppUpdateError(f"更新暂存目录无效或缺少 COZONE.app / DMG：{staged}，请重新下载更新")

        cur_exe_ref = _resolve_current_exe(current_exe, resolve=False)

        default_bundle = (
            "COZONE-Lite.app"
            if (is_app and staged.name.lower() == "cozone-lite.app")
            or (is_dmg and "-lite-" in staged.name.lower())
            else "COZONE.app"
        )
        target_app = _resolve_macos_target_app(cur_exe_ref, default_bundle=default_bundle)
        target_exe_str = str(PurePosixPath(target_app) / "Contents" / "MacOS" / "COZONE")
        script_path = staged.parent / f"apply_update_v{ver}.sh"
        script_text = _build_macos_sh(
            wait_pid=wait_pid,
            source_path=str(staged),
            is_dmg=is_dmg,
            target_app=target_app,
        )
        _atomic_write_bytes(script_path, script_text.encode("utf-8"))
        try:
            os.chmod(script_path, 0o700)
        except OSError:
            pass

        launched = False
        drain_report: dict[str, Any] | None = None
        if not dry_run:
            if run_drain_hooks:
                drain_report = run_pre_update_drain_hooks(timeout_s=drain_timeout_s)
            try:
                subprocess.Popen(
                    ["/bin/bash", str(script_path)],
                    close_fds=True,
                    start_new_session=True,
                )
            except OSError as exc:
                raise AppUpdateError(f"启动 macOS 更新助手失败: {exc}") from exc
            launched = True

        return {
            "mode": "macos_dmg" if is_dmg else "macos_app",
            "target_dir": target_app,
            "target_exe": target_exe_str,
            "script_path": str(script_path),
            "launched": launched,
            "drain": drain_report,
        }

    if raw_staged.suffix.lower() == ".exe" or (staged.is_file() and staged.suffix.lower() == ".exe"):
        if not staged.is_file():
            raise AppUpdateError(f"更新安装程序不存在或不可用：{raw_staged}，请重新下载更新")
        m_setup = _WIN_SETUP_RE.fullmatch(staged.name)
        if m_setup and m_setup.group(1) != ver:
            raise AppUpdateError(f"安装程序版本不匹配：{staged.name} 与目标版本 v{ver} 不一致")

        registered_sha = _lookup_verified_setup(staged)
        if expected_sha256 is not None:
            passed_sha = str(expected_sha256).strip().lower()
            if not _SHA256_HEX_RE.fullmatch(passed_sha):
                raise AppUpdateError("期望的 SHA-256 校验值格式无效")
            if registered_sha is not None and registered_sha.lower() != passed_sha:
                raise AppUpdateError("安装包 SHA-256 与当前进程已校验记录不一致，已拒绝启动")
            want_sha = passed_sha
        else:
            if registered_sha is None:
                raise AppUpdateError("安装包未经当前进程校验，拒绝启动安装程序（请重新下载更新）")
            want_sha = registered_sha.lower()

        actual_sha = _sha256_and_validate_pe_file(staged, max_bytes=_MAX_SETUP_BYTES)
        if actual_sha != want_sha:
            raise AppUpdateError(
                f"安装包在启动前被篡改或损坏 (SHA-256 校验失败): 期望 {want_sha[:16]}…，实际 {actual_sha[:16]}…"
            )

        cur_exe = _resolve_current_exe(current_exe, resolve=True)

        target_plan = planned_update_target(
            ver,
            current_exe=cur_exe,
            sys_platform=plat,
            setup=True,
            install_dir=install_dir,
        )
        target_dir = Path(target_plan["target_dir"])
        target_exe = Path(target_plan["target_exe"])
        cmd = build_inno_setup_args(
            staged,
            target_dir,
            wait_pid=wait_pid,
            create_shortcut=bool(create_shortcut),
        )

        launched = False
        drain_report = None
        if not dry_run:
            if run_drain_hooks:
                drain_report = run_pre_update_drain_hooks(timeout_s=drain_timeout_s)
            creationflags = (_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
            try:
                if launcher is not None:
                    _invoke_launcher(launcher, cmd, cwd=str(staged.parent), creationflags=creationflags)
                else:
                    subprocess.Popen(
                        cmd,
                        cwd=str(staged.parent),
                        creationflags=creationflags,
                        close_fds=True,
                    )
            except OSError as exc:
                raise AppUpdateError(f"启动 Windows 安装程序失败: {exc}") from exc
            if launcher is None and target_dir.is_dir():
                _desktop.set_shortcut_opt_out(target_dir, not create_shortcut)
            launched = True

        return {
            "mode": "windows_setup",
            "installer_path": str(staged),
            "target_dir": str(target_dir),
            "target_exe": str(target_exe),
            "script_path": "",
            "argv": list(cmd),
            "sha256": actual_sha,
            "create_shortcut": bool(create_shortcut),
            "launched": launched,
            "should_exit": launched,
            "drain": drain_report,
        }

    if not staged.is_dir() or not (staged / "COZONE.exe").is_file():
        raise AppUpdateError(f"更新暂存目录无效或缺少主程序：{staged}，请重新下载更新")

    cur_exe = _resolve_current_exe(current_exe, resolve=True)

    script_path = staged.parent / f"apply_update_v{ver}.ps1"
    launched = False
    drain_report = None
    if not dry_run and run_drain_hooks:
        drain_report = run_pre_update_drain_hooks(timeout_s=drain_timeout_s)

    if _is_standard_install(cur_exe):
        mode = "standard"
        local_appdata = _desktop.real_local_appdata() or Path(tempfile.gettempdir())
        target_dir = local_appdata / "Programs" / f"COZONE-v{ver}" / "COZONE"
        target_exe = target_dir / "COZONE.exe"

        if not dry_run:
            transactional_swap_install_dir(staged, target_dir)
            if cur_exe is not None and cur_exe.parent.is_dir() and cur_exe.parent.resolve() != target_dir.resolve():
                _copy_preserved_files(cur_exe.parent, target_dir, PRESERVED_INSTALL_CUSTOM_FILES, overwrite=False)

        script_text = _build_standard_ps1(
            wait_pid=wait_pid,
            target_dir=target_dir,
            target_exe=target_exe,
            version=ver,
            previous_exe=cur_exe,
            desktop=_desktop.desktop_dir(),
            default_dir=_desktop.default_install_dir(),
            shortcut_args=_shortcut_args(),
        )
    else:
        assert cur_exe is not None
        mode = "portable"
        target_dir = cur_exe.parent
        target_exe = target_dir / "COZONE.exe"
        script_text = _build_portable_ps1(
            wait_pid=wait_pid,
            staged_dir=staged,
            target_dir=target_dir,
            target_exe=target_exe,
            desktop=_desktop.desktop_dir(),
            default_dir=_desktop.default_install_dir(),
            shortcut_args=_shortcut_args(),
        )

    _atomic_write_bytes(script_path, script_text.encode("utf-8-sig"))

    if not dry_run:
        cmd = [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-WindowStyle",
            "Hidden",
            "-File",
            str(script_path),
        ]
        creationflags = (
            (_CREATE_NO_WINDOW | _DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP)
            if os.name == "nt"
            else 0
        )
        try:
            subprocess.Popen(cmd, creationflags=creationflags, close_fds=True)
        except OSError as exc:
            raise AppUpdateError(f"启动更新助手失败: {exc}") from exc
        launched = True

    return {
        "mode": mode,
        "target_dir": str(target_dir),
        "target_exe": str(target_exe),
        "script_path": str(script_path),
        "launched": launched,
        "drain": drain_report,
    }
