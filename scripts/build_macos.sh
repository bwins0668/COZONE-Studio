#!/usr/bin/env bash
# Build COZONE macOS .app bundles and compressed UDZO .dmg disk images (arm64 / x86_64).
#
# Usage:
#   bash scripts/build_macos.sh                        # builds Full + Lite for host arch
#   bash scripts/build_macos.sh --full --arch arm64    # Full COZONE.app + DMG only
#   bash scripts/build_macos.sh --lite --arch x86_64   # Lite COZONE-Lite.app + DMG only
#
# Outputs (under <out-root>/release, default ${TMPDIR:-/tmp}/cozone-macos-build/release):
#   COZONE-macos-<arch>-v<version>.dmg
#   COZONE-macos-<arch>-lite-v<version>.dmg
#   SHA256SUMS-macos-<arch>.txt

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

BUILD_FULL=0
BUILD_LITE=0
ARCH=""
OUT_ROOT="${OG_MACOS_OUT_ROOT:-}"
VENV_DIR="${OG_MACOS_VENV:-}"
SKIP_DEPS=0
NO_DMG=0

usage() {
    cat <<'EOF'
Usage: bash scripts/build_macos.sh [options]

Options:
  --full                Build Full variant (COZONE.app -> COZONE-macos-<arch>-v<ver>.dmg)
  --lite                Build Lite variant (COZONE-Lite.app -> COZONE-macos-<arch>-lite-v<ver>.dmg)
  --arch <arm64|x86_64> Target macOS architecture (default: host uname -m)
  --out-root <dir>      Output build/staging/release directory outside the repo
  --venv <dir>          Isolated build virtualenv path
  --skip-deps           Validate existing build venv against lock files without installing
  --no-dmg              Build, sign, and selfcheck .app bundles only (skip hdiutil DMG)
  -h, --help            Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --full)
            BUILD_FULL=1
            shift
            ;;
        --lite)
            BUILD_LITE=1
            shift
            ;;
        --arch)
            if [[ $# -lt 2 ]]; then
                echo "error: --arch requires arm64 or x86_64" >&2
                exit 2
            fi
            ARCH="$2"
            shift 2
            ;;
        --arch=*)
            ARCH="${1#*=}"
            shift
            ;;
        --out-root)
            OUT_ROOT="$2"
            shift 2
            ;;
        --venv)
            VENV_DIR="$2"
            shift 2
            ;;
        --skip-deps)
            SKIP_DEPS=1
            shift
            ;;
        --no-dmg)
            NO_DMG=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "error: unknown option '$1'" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [[ "${BUILD_FULL}" -eq 0 && "${BUILD_LITE}" -eq 0 ]]; then
    BUILD_FULL=1
fi

if [[ -z "${ARCH}" ]]; then
    RAW_ARCH="$(uname -m)"
    case "${RAW_ARCH}" in
        arm64|aarch64) ARCH="arm64" ;;
        x86_64|amd64)  ARCH="x86_64" ;;
        *)
            echo "error: unsupported host architecture '${RAW_ARCH}' (expected arm64 or x86_64)" >&2
            exit 2
            ;;
    esac
fi

if [[ "${ARCH}" != "arm64" && "${ARCH}" != "x86_64" ]]; then
    echo "error: --arch must be 'arm64' or 'x86_64', got '${ARCH}'" >&2
    exit 2
fi

if [[ "$(uname -s)" != "Darwin" ]]; then
    echo "error: scripts/build_macos.sh must run on macOS (Darwin)" >&2
    exit 2
fi

if [[ -z "${OUT_ROOT}" ]]; then
    OUT_ROOT="${TMPDIR:-/tmp}/cozone-macos-build"
fi
mkdir -p "${OUT_ROOT}"
OUT_ROOT="$(cd "${OUT_ROOT}" && pwd)"

if [[ -z "${VENV_DIR}" ]]; then
    VENV_DIR="${OUT_ROOT}/venv-${ARCH}"
fi

RELEASE_DIR="${OUT_ROOT}/release"
mkdir -p "${RELEASE_DIR}"

if [[ -n "${PYTHON_BIN:-}" ]]; then
    PYTHON_BOOTSTRAP="${PYTHON_BIN}"
elif command -v python3.12 >/dev/null 2>&1; then
    PYTHON_BOOTSTRAP="$(command -v python3.12)"
else
    PYTHON_BOOTSTRAP="python3"
fi
PY="${VENV_DIR}/bin/python"

if [[ ! -x "${PY}" ]]; then
    if [[ "${SKIP_DEPS}" -eq 1 ]]; then
        echo "error: --skip-deps requires an existing build venv at ${PY}" >&2
        exit 1
    fi
    "${PYTHON_BOOTSTRAP}" -m venv "${VENV_DIR}"
    "${PY}" -m pip install --upgrade pip
fi

LOCK_FILE="${REPO_ROOT}/requirements.lock.txt"
NATIVE_LOCK_FILE="${REPO_ROOT}/requirements.macos.native.txt"

if [[ "${SKIP_DEPS}" -eq 1 ]]; then
    "${PY}" - "${LOCK_FILE}" "${NATIVE_LOCK_FILE}" <<'PYEOF'
import importlib.metadata as metadata
import pathlib
import re
import sys

problems = []
count = 0
for filename in sys.argv[1:]:
    for line in pathlib.Path(filename).read_text(encoding="utf-8-sig").splitlines():
        match = re.match(r"^\s*([A-Za-z0-9_.-]+)==([^\s;#]+)", line)
        if not match:
            continue
        name, expected = match.groups()
        try:
            actual = metadata.version(name)
        except metadata.PackageNotFoundError:
            actual = "missing"
        count += 1
        if actual != expected:
            problems.append(f"{name}: installed {actual}, required {expected}")
if problems:
    raise SystemExit("Build venv does not match lock files:\n" + "\n".join(problems))
print(f"Validated {count} locked macOS dependencies")
PYEOF
else
    "${PY}" -m pip install -r "${LOCK_FILE}"
    "${PY}" -m pip install --no-deps -r "${NATIVE_LOCK_FILE}"
fi

VERSION="$("${PY}" - "${REPO_ROOT}/cozone/__init__.py" <<'PYEOF'
import pathlib
import re
import sys

text = pathlib.Path(sys.argv[1]).read_text(encoding="utf-8-sig")
match = re.search(r'__version__\s*=\s*"([^"]+)"', text)
if not match:
    raise SystemExit("Unable to parse __version__ from cozone/__init__.py")
print(match.group(1))
PYEOF
)"

echo "Building COZONE v${VERSION} for macOS (${ARCH})"

# Resolve external-test documentation: prefer the current version's doc (e.g. docs/v122-external-test.md)
# before falling back to newest docs/v*-external-test.md or legacy docs/v100-external-test.md.
VER_COMPACT="${VERSION//./}"
EXTERNAL_TEST_DOC=""
for _cand in \
    "${REPO_ROOT}/docs/v${VERSION}-external-test.md" \
    "${REPO_ROOT}/docs/v${VER_COMPACT}-external-test.md"; do
    if [[ -f "${_cand}" ]]; then
        EXTERNAL_TEST_DOC="${_cand}"
        break
    fi
done
if [[ -z "${EXTERNAL_TEST_DOC}" ]]; then
    EXTERNAL_TEST_DOC="$(ls -1 "${REPO_ROOT}"/docs/v*-external-test.md 2>/dev/null | sort | tail -n 1 || true)"
fi
if [[ -z "${EXTERNAL_TEST_DOC}" || ! -f "${EXTERNAL_TEST_DOC}" ]]; then
    EXTERNAL_TEST_DOC="${REPO_ROOT}/docs/v100-external-test.md"
fi

run_privacy_gate() {
    local target_tree="$1"
    local priv_words_file="${OUT_ROOT}/.private-words-check.txt"
    local local_user="${USERNAME:-${USER:-${LOGNAME:-}}}"
    if [[ "${local_user}" == "runner" || ${#local_user} -le 5 ]]; then
        if [[ -n "${HOME:-}" && "${HOME}" != *"/runner" && ${#HOME} -ge 6 ]]; then
            local_user="${HOME}"
        else
            local_user="ci_host_${RANDOM:-9999}"
        fi
    fi
    if [[ -n "${COZONE_PRIVATE_WORDS:-}" && -f "${COZONE_PRIVATE_WORDS}" ]]; then
        cp "${COZONE_PRIVATE_WORDS}" "${priv_words_file}"
        printf '\n%s\n' "${local_user}" >> "${priv_words_file}"
    elif [[ -f "${HOME}/.cozone-private-words.txt" ]]; then
        cp "${HOME}/.cozone-private-words.txt" "${priv_words_file}"
        printf '\n%s\n' "${local_user}" >> "${priv_words_file}"
    else
        printf '%s\n' "${local_user}" > "${priv_words_file}"
    fi
    COZONE_PRIVATE_WORDS="${priv_words_file}" USERNAME="${local_user}" \
        "${PY}" "${REPO_ROOT}/tools/privacy_gate.py" --tree "${target_tree}"
    rm -f "${priv_words_file}"
}

run_isolated_probes() {
    local app_path="$1"
    local variant="$2"
    local macos_bin="${app_path}/Contents/MacOS/COZONE"
    local probe_env_dir="${OUT_ROOT}/probe-${variant}-${ARCH}"

    if [[ ! -x "${macos_bin}" ]]; then
        echo "error: missing executable ${macos_bin}" >&2
        exit 1
    fi

    rm -rf "${probe_env_dir}"
    mkdir -p "${probe_env_dir}/home" "${probe_env_dir}/appdata" "${probe_env_dir}/local" "${probe_env_dir}/tmp"

    local selfcheck_json
    selfcheck_json="$(
        HOME="${probe_env_dir}/home" \
        APPDATA="${probe_env_dir}/appdata" \
        LOCALAPPDATA="${probe_env_dir}/local" \
        TMPDIR="${probe_env_dir}/tmp" \
        QT_QPA_PLATFORM="offscreen" \
        DENO_NO_UPDATE_CHECK="1" \
        "${macos_bin}" --selfcheck
    )"
    echo "selfcheck (${variant}): ${selfcheck_json}"

    "${PY}" - "${variant}" "${VERSION}" "${selfcheck_json}" <<'PYEOF'
import json
import sys

want_variant, want_version, raw = sys.argv[1], sys.argv[2], sys.argv[3]
info = json.loads(raw)
if info.get("variant") != want_variant:
    raise SystemExit(f"selfcheck variant mismatch: {info.get('variant')!r} != {want_variant!r}")
if info.get("version") != want_version:
    raise SystemExit(f"selfcheck version mismatch: {info.get('version')!r} != {want_version!r}")
want_we = want_variant == "full"
if bool(info.get("webengine")) is not want_we:
    raise SystemExit(f"selfcheck webengine={info.get('webengine')!r}, expected {want_we}")
if info.get("ffmpeg") is not True:
    raise SystemExit("selfcheck: bundled ffmpeg was not detected")
if info.get("multimedia") != "ffmpeg":
    raise SystemExit(f"selfcheck: multimedia backend mismatch: {info.get('multimedia')!r} != 'ffmpeg'")
if not info.get("js_runtime", {}).get("ok"):
    raise SystemExit(f"selfcheck: js_runtime failed: {info.get('js_runtime')}")
if "error" in info:
    raise SystemExit(f"selfcheck reported error: {info['error']}")
PYEOF

    local js_probe_json
    js_probe_json="$(
        HOME="${probe_env_dir}/home" \
        APPDATA="${probe_env_dir}/appdata" \
        LOCALAPPDATA="${probe_env_dir}/local" \
        TMPDIR="${probe_env_dir}/tmp" \
        QT_QPA_PLATFORM="offscreen" \
        DENO_NO_UPDATE_CHECK="1" \
        "${macos_bin}" --native-probe js
    )"
    echo "native-probe js (${variant}): ${js_probe_json}"

    "${PY}" - "${js_probe_json}" <<'PYEOF'
import json
import sys

info = json.loads(sys.argv[1])
if not info.get("ok") or info.get("probe") != "js":
    raise SystemExit(f"native-probe js failed: {info}")
PYEOF

    if [[ -d "${probe_env_dir}/appdata/COZONE" ]]; then
        echo "error: diagnostic probe wrote into isolated APPDATA/COZONE" >&2
        exit 1
    fi
    rm -rf "${probe_env_dir}"
}

build_variant() {
    local variant="$1"
    local og_lite="$2"
    local app_name="$3"
    local dmg_name="$4"
    local vol_name="$5"

    local dist_dir="${OUT_ROOT}/dist-${variant}-${ARCH}"
    local work_dir="${OUT_ROOT}/work-${variant}-${ARCH}"
    local stage_dir="${OUT_ROOT}/stage-${variant}-${ARCH}"
    local app_path="${dist_dir}/${app_name}"
    local dmg_path="${RELEASE_DIR}/${dmg_name}"

    rm -rf "${dist_dir}" "${work_dir}" "${stage_dir}"
    mkdir -p "${dist_dir}" "${work_dir}"

    # Verify .icns builder directly before invoking PyInstaller.
    "${PY}" "${REPO_ROOT}/tools/make_icns.py" \
        --input "${REPO_ROOT}/assets/cozone.png" \
        --output "${work_dir}/cozone.icns"
    "${PY}" "${REPO_ROOT}/tools/make_icns.py" --verify "${work_dir}/cozone.icns"

    (
        cd "${REPO_ROOT}"
        PATH="${VENV_DIR}/bin:/usr/bin:/bin:/usr/sbin:/sbin" \
        OG_LITE="${og_lite}" \
        OG_MACOS_ARCH="${ARCH}" \
        "${PY}" -m PyInstaller COZONE-macos.spec \
            --noconfirm \
            --clean \
            --distpath "${dist_dir}" \
            --workpath "${work_dir}"
    )

    if [[ ! -d "${app_path}" ]]; then
        echo "error: PyInstaller did not produce ${app_path}" >&2
        exit 1
    fi

    # Ensure executable permissions on main binary and bundled deno before sealing code signature.
    chmod 755 "${app_path}/Contents/MacOS/COZONE"
    if [[ -f "${app_path}/Contents/Frameworks/deno/deno" ]]; then
        chmod 755 "${app_path}/Contents/Frameworks/deno/deno"
    fi

    # Verify Mach-O otool -L @rpath dependency closure across Contents/ before sealing code signature.
    "${PY}" - "${app_path}" <<'PYEOF'
import os
import pathlib
import struct
import subprocess
import sys

app_path = pathlib.Path(sys.argv[1])
contents_dir = app_path / "Contents"
frameworks_dir = contents_dir / "Frameworks"

if not frameworks_dir.is_dir():
    raise SystemExit(f"Missing Frameworks directory: {frameworks_dir}")

available_names: set[str] = set()
available_rel_paths: set[str] = set()
for root, dirnames, filenames in os.walk(frameworks_dir, followlinks=False):
    root_path = pathlib.Path(root)
    for name in filenames:
        available_names.add(name)
        available_rel_paths.add(str((root_path / name).relative_to(frameworks_dir)).replace("\\", "/"))
    for dname in dirnames:
        dp = root_path / dname
        if dp.is_symlink():
            available_names.add(dname)
            available_rel_paths.add(str(dp.relative_to(frameworks_dir)).replace("\\", "/"))

MACHO_MAGICS = {
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
}
FAT_MAGICS = {b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca"}


def is_macho(path: pathlib.Path) -> bool:
    try:
        with path.open("rb") as fh:
            hdr = fh.read(8)
    except OSError:
        return False
    if len(hdr) < 4:
        return False
    magic = hdr[:4]
    if magic in MACHO_MAGICS:
        return True
    if magic in FAT_MAGICS and len(hdr) == 8:
        fmt = ">I" if magic == b"\xca\xfe\xba\xbe" else "<I"
        nfat = struct.unpack(fmt, hdr[4:8])[0]
        return 1 <= nfat <= 20
    return False


checked = 0
missing: list[str] = []
for root, _dirnames, filenames in os.walk(contents_dir, followlinks=False):
    root_path = pathlib.Path(root)
    for name in filenames:
        candidate = root_path / name
        if candidate.is_symlink() or not candidate.is_file() or not is_macho(candidate):
            continue
        checked += 1

        id_proc = subprocess.run(
            ["otool", "-D", str(candidate)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self_id_names: set[str] = set()
        if id_proc.returncode == 0:
            for line in id_proc.stdout.splitlines()[1:]:
                val = line.strip()
                if val and not val.endswith(":"):
                    self_id_names.add(pathlib.PurePosixPath(val).name)

        deps_proc = subprocess.run(
            ["otool", "-L", str(candidate)],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if deps_proc.returncode != 0:
            raise SystemExit(f"otool -L failed on {candidate}: {deps_proc.stderr.strip()}")

        for line in deps_proc.stdout.splitlines()[1:]:
            dep = line.strip().split(" (", 1)[0].strip()
            if not dep.startswith("@rpath/"):
                continue
            rel_dep = dep[len("@rpath/"):]
            dep_base = pathlib.PurePosixPath(rel_dep).name
            if dep_base in self_id_names:
                continue
            if (
                rel_dep not in available_rel_paths
                and dep_base not in available_names
                and not (frameworks_dir / rel_dep).exists()
            ):
                rel_bin = candidate.relative_to(app_path)
                missing.append(f"{rel_bin} -> {dep}")

if checked == 0:
    raise SystemExit(f"Mach-O otool -L closure check found 0 binaries under {contents_dir}")
if missing:
    raise SystemExit(
        "Mach-O otool -L closure check failed (missing dependencies under Contents/Frameworks):\n  "
        + "\n  ".join(missing)
    )
print(f"Mach-O otool -L closure check passed ({checked} binaries verified)")
PYEOF

    # Copy release documentation inside Contents/Resources/docs BEFORE codesign so the bundle seal stays intact.
    local app_docs_dir="${app_path}/Contents/Resources/docs"
    mkdir -p "${app_docs_dir}"
    cp "${REPO_ROOT}/README.md" "${app_docs_dir}/README.md"
    cp "${REPO_ROOT}/LICENSE" "${app_docs_dir}/LICENSE"
    cp "${REPO_ROOT}/THIRD_PARTY_NOTICES.md" "${app_docs_dir}/THIRD_PARTY_NOTICES.md"
    cp "${EXTERNAL_TEST_DOC}" "${app_docs_dir}/$(basename "${EXTERNAL_TEST_DOC}")"

    # Remove any dangling symlinks left by trimmed frameworks before sealing code signature.
    find "${app_path}" -type l ! -exec test -e {} \; -print -delete

    # Sign bundle with entitlements (Developer ID + hardened runtime when APPLE_SIGN_IDENTITY is set; ad-hoc otherwise).
    local entitlements_file="${REPO_ROOT}/assets/macos/entitlements.plist"
    if [[ ! -f "${entitlements_file}" ]]; then
        echo "error: missing entitlements plist at ${entitlements_file}" >&2
        exit 1
    fi
    if [[ -n "${APPLE_SIGN_IDENTITY:-}" ]]; then
        codesign --force --deep --options runtime --timestamp \
            --entitlements "${REPO_ROOT}/assets/macos/entitlements.plist" \
            --sign "${APPLE_SIGN_IDENTITY}" "${app_path}"
    else
        codesign --force --deep --sign - --entitlements "${REPO_ROOT}/assets/macos/entitlements.plist" "${app_path}"
    fi
    codesign --verify --deep --strict "${app_path}"

    # Isolated runtime verification: COZONE.app/Contents/MacOS/COZONE --selfcheck & --native-probe js.
    run_isolated_probes "${app_path}" "${variant}"

    if [[ "${NO_DMG}" -eq 1 ]]; then
        return 0
    fi

    # Stage DMG folder with .app bundle (ditto preserves macOS framework symlinks!), /Applications link, and one-click installer.
    mkdir -p "${stage_dir}"
    ditto "${app_path}" "${stage_dir}/${app_name}"
    ln -s /Applications "${stage_dir}/Applications"

    local cmd_script="${stage_dir}/安装并首次打开 COZONE.command"
    cat > "${cmd_script}" <<EOF
#!/usr/bin/env bash
set -euo pipefail

APP_NAME="${app_name}"
SCRIPT_DIR="\$(cd "\$(dirname "\$0")" && pwd)"
SRC_APP="\${SCRIPT_DIR}/\${APP_NAME}"
TARGET_APP="/Applications/\${APP_NAME}"

if [[ ! -d "\${SRC_APP}" ]]; then
    echo "错误：未在当前目录找到 \${APP_NAME}（\${SRC_APP}）" >&2
    exit 1
fi

echo "正在安装 \${APP_NAME}..."
if [[ -w "/Applications" ]] && { [[ ! -e "\${TARGET_APP}" ]] || [[ -w "\${TARGET_APP}" ]]; }; then
    rm -rf "\${TARGET_APP}"
    ditto "\${SRC_APP}" "\${TARGET_APP}"
else
    if ! osascript \\
        -e 'on run {srcApp, dstApp}' \\
        -e 'do shell script "rm -rf " & quoted form of dstApp & " && /usr/bin/ditto " & quoted form of srcApp & " " & quoted form of dstApp & " && (/usr/bin/xattr -dr com.apple.quarantine " & quoted form of dstApp & " 2>/dev/null || true)" with administrator privileges' \\
        -e 'end run' \\
        "\${SRC_APP}" "\${TARGET_APP}"; then
        echo "未能写入 /Applications，正在改为安装到当前用户的应用程序目录..."
        TARGET_APP="\$HOME/Applications/\${APP_NAME}"
        mkdir -p "\$HOME/Applications"
        rm -rf "\${TARGET_APP}"
        ditto "\${SRC_APP}" "\${TARGET_APP}"
    fi
fi

echo "正在清除 Gatekeeper 隔离属性..."
xattr -dr com.apple.quarantine "\${TARGET_APP}" 2>/dev/null || true

echo "安装完成：\${TARGET_APP}"
echo "正在首次打开 \${APP_NAME}..."
open -a "\${TARGET_APP}"
EOF
    chmod 755 "${cmd_script}"

    # Privacy gate on staged DMG payload before packing UDZO image.
    run_privacy_gate "${stage_dir}"

    rm -f "${dmg_path}"
    hdiutil create \
        -volname "${vol_name}" \
        -srcfolder "${stage_dir}" \
        -ov \
        -format UDZO \
        "${dmg_path}"
    hdiutil verify "${dmg_path}"

    if [[ -n "${APPLE_SIGN_IDENTITY:-}" ]]; then
        if [[ -n "${APPLE_NOTARY_PROFILE:-}" ]]; then
            xcrun notarytool submit "${dmg_path}" \
                --keychain-profile "${APPLE_NOTARY_PROFILE}" \
                --wait
            xcrun stapler staple "${dmg_path}"
        elif [[ -n "${APPLE_NOTARY_KEY_ID:-}" && -n "${APPLE_NOTARY_ISSUER_ID:-}" && -n "${APPLE_NOTARY_KEY_PATH:-}" ]]; then
            xcrun notarytool submit "${dmg_path}" \
                --key "${APPLE_NOTARY_KEY_PATH}" \
                --key-id "${APPLE_NOTARY_KEY_ID}" \
                --issuer "${APPLE_NOTARY_ISSUER_ID}" \
                --wait
            xcrun stapler staple "${dmg_path}"
        fi
    fi

    rm -rf "${stage_dir}"

    echo "Packaged DMG: ${dmg_path}"
}

if [[ "${BUILD_FULL}" -eq 1 ]]; then
    build_variant \
        "full" \
        "0" \
        "COZONE.app" \
        "COZONE-macos-${ARCH}-v${VERSION}.dmg" \
        "COZONE v${VERSION}"
fi

if [[ "${BUILD_LITE}" -eq 1 ]]; then
    build_variant \
        "lite" \
        "1" \
        "COZONE-Lite.app" \
        "COZONE-macos-${ARCH}-lite-v${VERSION}.dmg" \
        "COZONE Lite v${VERSION}"
fi

run_privacy_gate "${RELEASE_DIR}"

if [[ "${NO_DMG}" -eq 0 ]]; then
    SUMS_FILE="${RELEASE_DIR}/SHA256SUMS-macos-${ARCH}.txt"
    "${PY}" - "${RELEASE_DIR}" "${ARCH}" "${VERSION}" "${SUMS_FILE}" <<'PYEOF'
import hashlib
import pathlib
import sys

release_dir = pathlib.Path(sys.argv[1])
arch = sys.argv[2]
version = sys.argv[3]
sums_file = pathlib.Path(sys.argv[4])

dmgs = sorted(release_dir.glob(f"COZONE-macos-{arch}-*v{version}.dmg"), key=lambda p: p.name)
if not dmgs:
    raise SystemExit(f"No DMG files found in {release_dir} for {arch} v{version}")

lines = []
for dmg in dmgs:
    h = hashlib.sha256()
    with dmg.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    digest = h.hexdigest().lower()
    lines.append(f"{digest}  {dmg.name}")

sums_file.write_text("\n".join(lines) + "\n", encoding="utf-8", newline="\n")

# Read-back verification
for line in sums_file.read_text(encoding="utf-8").splitlines():
    if not line.strip():
        continue
    expected, filename = line.split("  ", 1)
    target = release_dir / filename
    actual = hashlib.sha256(target.read_bytes()).hexdigest().lower()
    if expected != actual or expected != expected.lower() or len(expected) != 64:
        raise SystemExit(f"SHA256 read-back mismatch for {filename}")
print(f"Wrote {sums_file.name}:\n" + "\n".join(lines))
PYEOF
fi

echo "macOS (${ARCH}) build completed cleanly in ${RELEASE_DIR}"
