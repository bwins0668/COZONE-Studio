"""Audit and safely reclaim untracked workspace bloat in a COZONE repository.

Safety invariants (always enforced in both ``--dry-run`` and ``--apply`` modes):
1. Hard-protect ALL git-tracked files reported by ``git ls-files -z`` (fail-closed if
   git listing fails).
2. Hard-skip quarantined untracked/dirty files (``cozone/__main__.py``,
   ``cozone/gui/app.py``, ``cozone/core/remote_agent.py``) — never touch or delete.
3. Build an immutable protected whitelist combining built-in ``docs/`` patterns with
   all ``docs/...`` paths dynamically discovered by scanning ``tests/`` and ``tools/``.
4. Restrict deletion strictly to explicit untracked workspace bloat:
   ``docs/handoff/``, ``docs/notes/``, root ``Microsoft/``, and cache artifacts
   (``__pycache__``, ``.pytest_cache``, ``.ruff_cache``, ``*.pyc``, ``*.pyo``).
   Never follow symlinks or directory junctions and never use ``shutil.rmtree``.

CLI usage:
    python tools/repo_slim_audit.py --repo <path> [--dry-run | --apply] [--json-out <path>]
"""
from __future__ import annotations

import argparse
import ast
from dataclasses import dataclass, field
from datetime import datetime, timezone
import fnmatch
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
from typing import Any, Iterable, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]

IMMUTABLE_PROTECTED_PATTERNS: tuple[str, ...] = (
    "docs/audit*",
    "docs/screenshots*",
    "docs/soak*",
    "docs/history*",
    "docs/review*",
    "docs/*external-test.md",
    "docs/dy_service_memory.md",
    "docs/http-cookies.html",
    "docs/readme.txt",
)

QUARANTINED_FILES: frozenset[str] = frozenset(
    {
        "cozone/__main__.py",
        "cozone/gui/app.py",
        "cozone/core/remote_agent.py",
    }
)

CACHE_DIR_NAMES: dict[str, str] = {
    ".pytest_cache": "pytest_cache",
    ".ruff_cache": "ruff_cache",
    "__pycache__": "pycache",
}

BYTECODE_SUFFIXES: frozenset[str] = frozenset({".pyc", ".pyo"})

CATEGORY_ORDER: tuple[str, ...] = (
    "docs_handoff",
    "docs_notes",
    "root_microsoft",
    "pycache",
    "pytest_cache",
    "ruff_cache",
    "python_bytecode",
)

CATEGORY_LABELS: dict[str, str] = {
    "docs_handoff": "docs/handoff/",
    "docs_notes": "docs/notes/",
    "root_microsoft": "Microsoft/ (root)",
    "pycache": "__pycache__/",
    "pytest_cache": ".pytest_cache/",
    "ruff_cache": ".ruff_cache/",
    "python_bytecode": "*.pyc / *.pyo",
}

SCAN_DIRS: tuple[str, ...] = ("tests", "tools")

# Exclude this tool and its own test suite from dynamic scanning so mentions of
# bloat targets (docs/handoff/, docs/notes/) inside the slimming tool itself do
# not accidentally whitelist those bloat directories after merge.
SCAN_EXCLUDE_RELPATHS: frozenset[str] = frozenset(
    {
        "tools/repo_slim_audit.py",
        "tests/test_v115_s08_repo_slimming.py",
    }
)

_SKIP_SCAN_DIR_NAMES: frozenset[str] = frozenset(
    {".git", "__pycache__", ".pytest_cache", ".ruff_cache", "node_modules"}
)

_BINARY_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pyc",
        ".pyo",
        ".pyd",
        ".dll",
        ".exe",
        ".so",
        ".dylib",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".icns",
        ".svgz",
        ".zip",
        ".gz",
        ".tar",
        ".bz2",
        ".xz",
        ".7z",
        ".rar",
        ".pdf",
        ".mp3",
        ".mp4",
        ".m4a",
        ".wav",
        ".flac",
        ".ogg",
        ".mkv",
        ".avi",
        ".ttf",
        ".otf",
        ".woff",
        ".woff2",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".bin",
    }
)

_MAX_SCAN_FILE_BYTES = 2 * 1024 * 1024
_DOCS_LITERAL_RE = re.compile(
    r"""(?<![A-Za-z0-9_./\\-])(?:\.\.?[/\\])*docs(?:[/\\]+[^\s"'`<>()\[\]{},;:|]+)+"""
)
_TRAILING_PUNCT = ".,;:!?)\"'`]}"
_GLOB_CHARS = frozenset({"*", "?", "[", "]"})
_PATH_CALL_NAMES = frozenset({"Path", "PurePath", "PurePosixPath", "PureWindowsPath", "join", "joinpath"})
# Bare bloat root directory names must not blanket-whitelist the entire bloat
# directory when referenced generically (e.g. a directory check); tracked files
# inside them are hard-protected by git ls-files, and specific referenced files
# (len(parts) >= 3, e.g. docs/notes/keep.md) are still dynamically whitelisted.
_BARE_BLOAT_DOCS_ROOTS: frozenset[str] = frozenset({"docs/handoff", "docs/notes"})


class RepoSlimError(RuntimeError):
    """Raised when repository invariants cannot be safely verified."""


@dataclass(frozen=True)
class BloatFile:
    rel_path: str
    category: str
    size_bytes: int


@dataclass
class CategoryStats:
    file_count: int = 0
    bytes: int = 0
    removed_file_count: int = 0
    removed_bytes: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_count": self.file_count,
            "bytes": self.bytes,
            "mb": bytes_to_mb(self.bytes),
            "removed_file_count": self.removed_file_count,
            "removed_bytes": self.removed_bytes,
            "removed_mb": bytes_to_mb(self.removed_bytes),
        }


@dataclass
class AuditResult:
    mode: str
    repo: str
    generated_at: str
    tracked_file_count: int
    immutable_whitelist_patterns: list[str]
    dynamic_whitelist_paths: list[str]
    effective_whitelist: list[str]
    dynamic_whitelist_sources: dict[str, list[str]]
    quarantined_rules: list[str]
    quarantined_skipped: list[dict[str, Any]]
    tracked_protected_in_bloat_scope: list[str]
    whitelist_protected_in_bloat_scope: list[dict[str, str]]
    categories: dict[str, CategoryStats] = field(default_factory=dict)
    candidates: list[BloatFile] = field(default_factory=list)
    removed_files: list[str] = field(default_factory=list)
    empty_dirs_candidates: list[str] = field(default_factory=list)
    removed_dirs: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    @property
    def bloat_file_count(self) -> int:
        return len(self.candidates)

    @property
    def bloat_bytes(self) -> int:
        return sum(item.size_bytes for item in self.candidates)

    @property
    def reclaimed_file_count(self) -> int:
        return sum(cat.removed_file_count for cat in self.categories.values())

    @property
    def reclaimed_bytes(self) -> int:
        return sum(cat.removed_bytes for cat in self.categories.values())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "1.0",
            "mode": self.mode,
            "repo": self.repo,
            "generated_at": self.generated_at,
            "summary": {
                "bloat_file_count": self.bloat_file_count,
                "bloat_bytes": self.bloat_bytes,
                "bloat_mb": bytes_to_mb(self.bloat_bytes),
                "reclaimable_file_count": self.bloat_file_count,
                "reclaimable_bytes": self.bloat_bytes,
                "reclaimable_mb": bytes_to_mb(self.bloat_bytes),
                "reclaimed_file_count": self.reclaimed_file_count,
                "reclaimed_bytes": self.reclaimed_bytes,
                "reclaimed_mb": bytes_to_mb(self.reclaimed_bytes),
                "empty_dirs_candidate_count": len(self.empty_dirs_candidates),
                "empty_dirs_removed_count": len(self.removed_dirs),
                "tracked_file_count": self.tracked_file_count,
                "tracked_in_bloat_scope_protected": len(self.tracked_protected_in_bloat_scope),
                "quarantined_present_skipped": sum(
                    1 for entry in self.quarantined_skipped if entry.get("exists")
                ),
                "whitelist_protected_in_bloat_scope": len(self.whitelist_protected_in_bloat_scope),
                "error_count": len(self.errors),
            },
            "categories": {
                key: self.categories[key].to_dict() for key in CATEGORY_ORDER
            },
            "protections": {
                "immutable_whitelist_patterns": list(self.immutable_whitelist_patterns),
                "dynamic_whitelist_paths": list(self.dynamic_whitelist_paths),
                "effective_whitelist": list(self.effective_whitelist),
                "dynamic_whitelist_sources": {
                    k: list(v) for k, v in sorted(self.dynamic_whitelist_sources.items())
                },
                "quarantined_rules": list(self.quarantined_rules),
                "quarantined_skipped": list(self.quarantined_skipped),
                "tracked_protected_in_bloat_scope": list(self.tracked_protected_in_bloat_scope),
                "whitelist_protected_in_bloat_scope": list(self.whitelist_protected_in_bloat_scope),
            },
            "candidates": [
                {
                    "path": item.rel_path,
                    "category": item.category,
                    "bytes": item.size_bytes,
                }
                for item in self.candidates
            ],
            "removed_files": list(self.removed_files),
            "empty_dirs_candidates": list(self.empty_dirs_candidates),
            "removed_dirs": list(self.removed_dirs),
            "errors": list(self.errors),
        }


def bytes_to_mb(num_bytes: int) -> float:
    return round(num_bytes / (1024 * 1024), 4)


def _is_junction_or_symlink(path: Path) -> bool:
    if path.is_symlink():
        return True
    is_junction = getattr(os.path, "isjunction", None)
    if callable(is_junction):
        try:
            return bool(is_junction(path))
        except OSError:
            return False
    return False


def _normalize_rel_posix(raw: str) -> str:
    text = raw.replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    text = re.sub(r"/+", "/", text)
    return text.strip("/")


def _normalize_docs_pattern(raw: str) -> str | None:
    cleaned = raw.strip().rstrip(_TRAILING_PUNCT)
    cleaned = cleaned.replace("\\\\", "/").replace("\\", "/")
    cleaned = re.sub(r"/+", "/", cleaned)
    while cleaned.startswith("../") or cleaned.startswith("./"):
        cleaned = cleaned[3:] if cleaned.startswith("../") else cleaned[2:]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return None
    if any(ch.isspace() for ch in cleaned) or ":" in cleaned:
        return None
    parts = cleaned.split("/")
    if len(parts) < 2 or parts[0].lower() != "docs":
        return None
    if any(part in ("", ".", "..") for part in parts):
        return None
    # Reject degenerate catch-all patterns like docs/* or docs/** that would
    # mask docs/handoff/ and docs/notes/.
    first_sub = parts[1]
    stripped_wild = first_sub.replace("*", "").replace("?", "").strip()
    if not stripped_wild:
        return None
    # Normalize canonical prefix casing to "docs/...".
    parts[0] = "docs"
    normalized = "/".join(parts)
    if normalized.lower() in _BARE_BLOAT_DOCS_ROOTS:
        return None
    return normalized


def _find_git_executable() -> str:
    found = shutil.which("git")
    if found:
        return found
    win_default = Path(r"C:\Program Files\Git\cmd\git.exe")
    if win_default.is_file():
        return str(win_default)
    raise RepoSlimError("git executable not found on PATH; refusing to proceed without git ls-files")


def get_tracked_files(repo: Path) -> frozenset[str]:
    """Return all git-tracked relative POSIX paths via read-only ``git ls-files -z``."""
    git_exe = _find_git_executable()
    cmd = [
        git_exe,
        "--no-optional-locks",
        "-C",
        str(repo),
        "-c",
        "core.quotepath=false",
        "ls-files",
        "-z",
    ]
    proc = subprocess.run(cmd, capture_output=True)
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RepoSlimError(
            f"git ls-files failed for {repo} (rc={proc.returncode}): {stderr or 'not a git repository'}"
        )
    tracked: set[str] = set()
    for raw_entry in proc.stdout.split(b"\x00"):
        if not raw_entry:
            continue
        rel = _normalize_rel_posix(raw_entry.decode("utf-8", errors="surrogateescape"))
        if rel:
            tracked.add(rel)
    return frozenset(tracked)


def _flatten_div_chain(node: ast.AST) -> list[str | None]:
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
        return _flatten_div_chain(node.left) + _flatten_div_chain(node.right)
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return [node.value]
    if isinstance(node, ast.JoinedStr):
        joined = _joined_str_to_glob(node)
        return [joined] if joined else [None]
    return [None]


def _joined_str_to_glob(node: ast.JoinedStr) -> str | None:
    pieces: list[str] = []
    for part in node.values:
        if isinstance(part, ast.Constant) and isinstance(part.value, str):
            pieces.append(part.value)
        else:
            pieces.append("*")
    text = "".join(pieces)
    return text if text else None


def _extract_docs_from_sequence(parts: Sequence[str | None]) -> list[str]:
    found: list[str] = []
    for idx, seg in enumerate(parts):
        if seg is None:
            continue
        norm = seg.replace("\\", "/").strip("/")
        if norm.lower() == "docs":
            collected = ["docs"]
            for nxt in parts[idx + 1 :]:
                if nxt is None:
                    break
                sub = nxt.replace("\\", "/").strip("/")
                if not sub:
                    break
                collected.append(sub)
            if len(collected) >= 2:
                candidate = _normalize_docs_pattern("/".join(collected))
                if candidate:
                    found.append(candidate)
        elif norm.lower().startswith("docs/"):
            collected = [norm]
            for nxt in parts[idx + 1 :]:
                if nxt is None:
                    break
                sub = nxt.replace("\\", "/").strip("/")
                if not sub:
                    break
                collected.append(sub)
            candidate = _normalize_docs_pattern("/".join(collected))
            if candidate:
                found.append(candidate)
    return found


def _extract_docs_paths_from_python_ast(source: str) -> set[str]:
    found: set[str] = set()
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return found

    visited_divs: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
            if id(node) in visited_divs:
                continue
            # Mark nested BinOp(Div) nodes so we process each full chain once.
            cur: ast.AST = node
            while isinstance(cur, ast.BinOp) and isinstance(cur.op, ast.Div):
                visited_divs.add(id(cur))
                cur = cur.left
            parts = _flatten_div_chain(node)
            found.update(_extract_docs_from_sequence(parts))
        elif isinstance(node, ast.Call):
            func_name = ""
            if isinstance(node.func, ast.Name):
                func_name = node.func.id
            elif isinstance(node.func, ast.Attribute):
                func_name = node.func.attr
            if func_name in _PATH_CALL_NAMES:
                args_parts: list[str | None] = []
                for arg in node.args:
                    if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                        args_parts.append(arg.value)
                    elif isinstance(arg, ast.JoinedStr):
                        args_parts.append(_joined_str_to_glob(arg))
                    else:
                        args_parts.append(None)
                found.update(_extract_docs_from_sequence(args_parts))
        elif isinstance(node, ast.JoinedStr):
            pattern = _joined_str_to_glob(node)
            if pattern:
                found.update(_extract_docs_paths_from_text(pattern))
    return found


def _extract_docs_paths_from_text(text: str) -> set[str]:
    found: set[str] = set()
    for match in _DOCS_LITERAL_RE.finditer(text):
        candidate = _normalize_docs_pattern(match.group(0))
        if candidate:
            found.add(candidate)
    return found


def scan_dynamic_docs_whitelist(repo: Path) -> tuple[tuple[str, ...], dict[str, list[str]]]:
    """Scan ``tests/`` and ``tools/`` for all referenced ``docs/...`` paths.

    Returns ``(sorted_unique_paths, path_to_source_files_map)``.
    """
    sources_map: dict[str, set[str]] = {}
    for scan_dir_name in SCAN_DIRS:
        scan_root = repo / scan_dir_name
        if not scan_root.is_dir() or _is_junction_or_symlink(scan_root):
            continue
        for root_str, dirnames, filenames in os.walk(scan_root, followlinks=False):
            root_path = Path(root_str)
            dirnames[:] = [
                d
                for d in sorted(dirnames)
                if d not in _SKIP_SCAN_DIR_NAMES and not _is_junction_or_symlink(root_path / d)
            ]
            for filename in sorted(filenames):
                file_path = root_path / filename
                if _is_junction_or_symlink(file_path):
                    continue
                if file_path.suffix.lower() in _BINARY_SUFFIXES:
                    continue
                rel_posix = _normalize_rel_posix(file_path.relative_to(repo).as_posix())
                if rel_posix.lower() in {p.lower() for p in SCAN_EXCLUDE_RELPATHS}:
                    continue
                try:
                    st = file_path.stat()
                except OSError:
                    continue
                if st.st_size > _MAX_SCAN_FILE_BYTES:
                    continue
                try:
                    raw = file_path.read_bytes()
                except OSError:
                    continue
                if b"\x00" in raw:
                    continue
                text = raw.decode("utf-8", errors="ignore")
                discovered = _extract_docs_paths_from_text(text)
                if file_path.suffix.lower() == ".py":
                    discovered |= _extract_docs_paths_from_python_ast(text)
                for pattern in discovered:
                    sources_map.setdefault(pattern, set()).add(rel_posix)

    sorted_paths = tuple(sorted(sources_map.keys(), key=lambda s: s.lower()))
    serialized_sources = {k: sorted(v) for k, v in sources_map.items()}
    return sorted_paths, serialized_sources


def build_effective_whitelist(repo: Path) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, list[str]]]:
    """Return ``(effective_whitelist, dynamic_whitelist, dynamic_sources_map)``."""
    dynamic_paths, sources_map = scan_dynamic_docs_whitelist(repo)
    seen_lower: set[str] = set()
    effective: list[str] = []
    for pat in (*IMMUTABLE_PROTECTED_PATTERNS, *dynamic_paths):
        low = pat.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            effective.append(pat)
    return tuple(effective), dynamic_paths, sources_map


def match_protected_whitelist(rel_posix: str, whitelist_patterns: Iterable[str]) -> str | None:
    """Return the first matching whitelist pattern if ``rel_posix`` is protected, else ``None``."""
    norm = _normalize_rel_posix(rel_posix)
    if not norm:
        return None
    norm_low = norm.lower()
    parts_low = norm_low.split("/")
    ancestors_low = ["/".join(parts_low[:i]) for i in range(1, len(parts_low))]

    for pattern in whitelist_patterns:
        pat_norm = _normalize_rel_posix(pattern)
        if not pat_norm:
            continue
        pat_low = pat_norm.lower()
        if any(ch in pat_low for ch in _GLOB_CHARS):
            if fnmatch.fnmatchcase(norm_low, pat_low):
                return pattern
            if any(fnmatch.fnmatchcase(anc, pat_low) for anc in ancestors_low):
                return pattern
        else:
            if norm_low == pat_low or norm_low.startswith(pat_low + "/"):
                return pattern
    return None


def classify_bloat_file(rel_posix: str) -> str | None:
    """Classify a relative POSIX path into a bloat category, or ``None`` if not bloat."""
    norm = _normalize_rel_posix(rel_posix)
    if not norm:
        return None
    parts = norm.split("/")
    parts_low = [p.lower() for p in parts]

    if len(parts_low) >= 2 and parts_low[0] == "docs" and parts_low[1] == "handoff":
        return "docs_handoff"
    if len(parts_low) >= 2 and parts_low[0] == "docs" and parts_low[1] == "notes":
        return "docs_notes"
    if len(parts_low) >= 2 and parts_low[0] == "microsoft":
        return "root_microsoft"

    # Cache directories anywhere inside the workspace (excluding .git, filtered by walk).
    parent_parts_low = parts_low[:-1]
    if ".pytest_cache" in parent_parts_low:
        return "pytest_cache"
    if ".ruff_cache" in parent_parts_low:
        return "ruff_cache"
    if "__pycache__" in parent_parts_low:
        return "pycache"

    suffix = Path(parts_low[-1]).suffix
    if suffix in BYTECODE_SUFFIXES:
        return "python_bytecode"
    return None


def is_bloat_directory(rel_posix: str) -> bool:
    """Return True if ``rel_posix`` is a directory eligible for empty-dir pruning."""
    norm = _normalize_rel_posix(rel_posix)
    if not norm:
        return False
    parts_low = [p.lower() for p in norm.split("/")]
    if len(parts_low) >= 2 and parts_low[0] == "docs" and parts_low[1] in ("handoff", "notes"):
        return True
    if parts_low[0] == "microsoft":
        return True
    if any(part in CACHE_DIR_NAMES for part in parts_low):
        return True
    return False


def _is_within_repo(repo_resolved: Path, target: Path) -> bool:
    try:
        target.resolve().relative_to(repo_resolved)
        return True
    except ValueError:
        return False


def _unlink_safe(path: Path) -> None:
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()


def audit_repo(repo: Path, *, apply: bool = False) -> AuditResult:
    """Audit (and when ``apply=True``, safely reclaim) untracked workspace bloat."""
    repo_path = repo.resolve()
    if not repo_path.is_dir():
        raise RepoSlimError(f"Repository path does not exist or is not a directory: {repo_path}")

    tracked_files = get_tracked_files(repo_path)
    tracked_lookup = {p.lower() for p in tracked_files} if os.name == "nt" else set(tracked_files)
    quarantined_lookup = {p.lower() for p in QUARANTINED_FILES}

    effective_whitelist, dynamic_whitelist, dynamic_sources = build_effective_whitelist(repo_path)

    categories: dict[str, CategoryStats] = {key: CategoryStats() for key in CATEGORY_ORDER}
    candidates: list[BloatFile] = []
    tracked_protected_in_bloat: list[str] = []
    whitelist_protected_in_bloat: list[dict[str, str]] = []
    bloat_dirs_seen: set[str] = set()
    errors: list[str] = []

    quarantined_skipped: list[dict[str, Any]] = []
    for q_rel in sorted(QUARANTINED_FILES):
        q_path = repo_path / Path(q_rel)
        q_key = q_rel.lower() if os.name == "nt" else q_rel
        quarantined_skipped.append(
            {
                "path": q_rel,
                "tracked": q_key in tracked_lookup,
                "exists": q_path.exists() or q_path.is_symlink(),
            }
        )

    for root_str, dirnames, filenames in os.walk(repo_path, followlinks=False):
        root_path = Path(root_str)
        # Never enter .git or follow symlinks / directory junctions.
        pruned_dirs: list[str] = []
        for d in sorted(dirnames):
            if d == ".git":
                continue
            d_path = root_path / d
            if _is_junction_or_symlink(d_path):
                continue
            pruned_dirs.append(d)
            d_rel = _normalize_rel_posix(d_path.relative_to(repo_path).as_posix())
            if is_bloat_directory(d_rel) and match_protected_whitelist(d_rel, effective_whitelist) is None:
                bloat_dirs_seen.add(d_rel)
        dirnames[:] = pruned_dirs

        for filename in sorted(filenames):
            if filename == ".git":
                continue
            file_path = root_path / filename
            if _is_junction_or_symlink(file_path):
                continue
            rel_posix = _normalize_rel_posix(file_path.relative_to(repo_path).as_posix())
            rel_key = rel_posix.lower() if os.name == "nt" else rel_posix

            # Layer 1: Hard-skip quarantined files before anything else.
            if rel_posix.lower() in quarantined_lookup:
                continue

            bloat_cat = classify_bloat_file(rel_posix)
            if bloat_cat is None:
                continue

            # Layer 2: Hard-protect ALL git-tracked files.
            if rel_key in tracked_lookup:
                tracked_protected_in_bloat.append(rel_posix)
                continue

            # Layer 3: Immutable & dynamic protected docs whitelist.
            matched_rule = match_protected_whitelist(rel_posix, effective_whitelist)
            if matched_rule is not None:
                whitelist_protected_in_bloat.append({"path": rel_posix, "matched_rule": matched_rule})
                continue

            # Layer 4: Verified untracked workspace bloat candidate.
            try:
                size_bytes = file_path.lstat().st_size
            except OSError as exc:
                errors.append(f"stat failed for {rel_posix}: {exc}")
                continue
            candidates.append(BloatFile(rel_path=rel_posix, category=bloat_cat, size_bytes=size_bytes))
            categories[bloat_cat].file_count += 1
            categories[bloat_cat].bytes += size_bytes

    candidates.sort(key=lambda item: item.rel_path)
    tracked_protected_in_bloat.sort()
    whitelist_protected_in_bloat.sort(key=lambda item: item["path"])

    # Determine which bloat directories would become empty (deepest first).
    candidate_rel_set = {item.rel_path.lower() if os.name == "nt" else item.rel_path for item in candidates}
    bloat_dirs_sorted_deepest = sorted(
        bloat_dirs_seen,
        key=lambda d: (d.count("/"), len(d), d),
        reverse=True,
    )
    empty_dirs_candidates: list[str] = []
    will_be_removed_dirs: set[str] = set()
    for d_rel in bloat_dirs_sorted_deepest:
        d_path = repo_path / Path(d_rel)
        try:
            entries = list(d_path.iterdir())
        except OSError:
            continue
        all_removable = True
        for entry in entries:
            e_rel = _normalize_rel_posix(entry.relative_to(repo_path).as_posix())
            if _is_junction_or_symlink(entry):
                all_removable = False
                break
            if entry.is_dir():
                if e_rel not in will_be_removed_dirs:
                    all_removable = False
                    break
            else:
                e_key = e_rel.lower() if os.name == "nt" else e_rel
                if e_key not in candidate_rel_set:
                    all_removable = False
                    break
        if all_removable:
            will_be_removed_dirs.add(d_rel)
            empty_dirs_candidates.append(d_rel)

    removed_files: list[str] = []
    removed_dirs: list[str] = []

    if apply:
        for item in candidates:
            rel_key = item.rel_path.lower() if os.name == "nt" else item.rel_path
            # Defense-in-depth re-verification immediately prior to unlink.
            if item.rel_path.lower() in quarantined_lookup:
                continue
            if rel_key in tracked_lookup:
                continue
            if match_protected_whitelist(item.rel_path, effective_whitelist) is not None:
                continue
            target = repo_path / Path(item.rel_path)
            if _is_junction_or_symlink(target):
                continue
            if not _is_within_repo(repo_path, target.parent):
                errors.append(f"refused to delete path outside repo: {item.rel_path}")
                continue
            try:
                _unlink_safe(target)
                removed_files.append(item.rel_path)
                categories[item.category].removed_file_count += 1
                categories[item.category].removed_bytes += item.size_bytes
            except OSError as exc:
                errors.append(f"unlink failed for {item.rel_path}: {exc}")

        # Bottom-up prune strictly empty bloat directories via os.rmdir().
        for d_rel in empty_dirs_candidates:
            if match_protected_whitelist(d_rel, effective_whitelist) is not None:
                continue
            d_path = repo_path / Path(d_rel)
            if not d_path.exists() or _is_junction_or_symlink(d_path):
                continue
            if not _is_within_repo(repo_path, d_path):
                continue
            try:
                os.rmdir(d_path)
                removed_dirs.append(d_rel)
            except OSError:
                # Non-empty or locked directory — safely leave intact.
                pass

    return AuditResult(
        mode="apply" if apply else "dry-run",
        repo=repo_path.as_posix(),
        generated_at=datetime.now(timezone.utc).isoformat(),
        tracked_file_count=len(tracked_files),
        immutable_whitelist_patterns=list(IMMUTABLE_PROTECTED_PATTERNS),
        dynamic_whitelist_paths=list(dynamic_whitelist),
        effective_whitelist=list(effective_whitelist),
        dynamic_whitelist_sources=dynamic_sources,
        quarantined_rules=sorted(QUARANTINED_FILES),
        quarantined_skipped=quarantined_skipped,
        tracked_protected_in_bloat_scope=tracked_protected_in_bloat,
        whitelist_protected_in_bloat_scope=whitelist_protected_in_bloat,
        categories=categories,
        candidates=candidates,
        removed_files=removed_files,
        empty_dirs_candidates=empty_dirs_candidates,
        removed_dirs=removed_dirs,
        errors=errors,
    )


def format_summary(result: AuditResult) -> str:
    """Render a concise human-readable audit/reclaim summary."""
    mode_tag = "APPLY" if result.mode == "apply" else "DRY-RUN"
    lines = [
        f"[repo_slim_audit] mode={mode_tag} repo={result.repo}",
        (
            f"  protections: tracked={result.tracked_file_count} "
            f"(in_bloat_scope_protected={len(result.tracked_protected_in_bloat_scope)}), "
            f"whitelist_rules={len(result.effective_whitelist)} "
            f"(immutable={len(result.immutable_whitelist_patterns)}, dynamic={len(result.dynamic_whitelist_paths)}, "
            f"in_bloat_scope_protected={len(result.whitelist_protected_in_bloat_scope)}), "
            f"quarantined_skipped={sum(1 for q in result.quarantined_skipped if q.get('exists'))}/{len(result.quarantined_rules)}"
        ),
    ]
    for key in CATEGORY_ORDER:
        cat = result.categories[key]
        label = CATEGORY_LABELS[key]
        if result.mode == "apply":
            lines.append(
                f"  - {label:20s}: {cat.removed_file_count:6d}/{cat.file_count:<6d} files removed, "
                f"{bytes_to_mb(cat.removed_bytes):8.2f} MB reclaimed"
            )
        else:
            lines.append(
                f"  - {label:20s}: {cat.file_count:6d} files, {bytes_to_mb(cat.bytes):8.2f} MB reclaimable"
            )
    if result.mode == "apply":
        lines.append(
            f"  TOTAL RECLAIMED: {result.reclaimed_file_count} files, "
            f"{bytes_to_mb(result.reclaimed_bytes):.2f} MB "
            f"(empty_dirs_removed={len(result.removed_dirs)}, errors={len(result.errors)})"
        )
    else:
        lines.append(
            f"  TOTAL RECLAIMABLE (dry-run, 0 deleted): {result.bloat_file_count} files, "
            f"{bytes_to_mb(result.bloat_bytes):.2f} MB "
            f"(empty_dirs_candidates={len(result.empty_dirs_candidates)}, errors={len(result.errors)})"
        )
    return "\n".join(lines)


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Audit and safely reclaim untracked COZONE workspace bloat."
    )
    parser.add_argument(
        "--repo",
        type=Path,
        default=REPO_ROOT,
        help="Path to the target git repository (default: current repository root).",
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--dry-run",
        action="store_true",
        help="Audit only without deleting files (default).",
    )
    mode_group.add_argument(
        "--apply",
        action="store_true",
        help="Safely remove identified untracked workspace bloat.",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional path to write the structured JSON audit report.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    try:
        result = audit_repo(args.repo, apply=bool(args.apply))
    except RepoSlimError as exc:
        print(f"[repo_slim_audit] ERROR: {exc}", file=sys.stderr)
        return 2

    if args.json_out is not None:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )

    print(format_summary(result))
    return 1 if result.errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
