"""Tests for v1.1.5 S08 workspace slimming audit tool and .gitignore hygiene.

Covers:
1. Dynamic scanning of tests/ and tools/ plus immutable docs/ whitelist preservation.
2. Hard-protection of all git-tracked (and staged) files including non-ASCII names.
3. Hard-skipping of quarantined dirty/untracked files without touching content or mtime.
4. Safe removal of untracked workspace bloat (docs/handoff/, docs/notes/, root Microsoft/,
   __pycache__/, .pytest_cache/, .ruff_cache/, *.pyc, *.pyo) with exact count & MB metrics.
5. Fail-closed non-git rejection, default dry-run CLI behavior, and idempotency.
6. .gitignore coverage for docs/handoff/, docs/notes/, /Microsoft/, *.part, .ruff_cache/.
7. Read-only dry-run audit against current worktree and D:/cz93 (when present).
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
TOOL_PATH = REPO_ROOT / "tools" / "repo_slim_audit.py"
PRIVACY_GATE_PATH = REPO_ROOT / "tools" / "privacy_gate.py"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tools import release_gate  # noqa: E402
from tools import repo_slim_audit as rsa  # noqa: E402


def _git_exe() -> str:
    found = shutil.which("git")
    if found:
        return found
    win_git = Path(r"C:\Program Files\Git\cmd\git.exe")
    if win_git.is_file():
        return str(win_git)
    pytest.skip("git executable not available")


def _run_git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    cmd = [
        _git_exe(),
        "-C",
        str(repo),
        "-c",
        "core.quotepath=false",
        "-c",
        "user.name=TestRunner",
        "-c",
        "user.email=testrunner@users.noreply.github.com",
        *args,
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, f"git {args} failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    return proc


def _write(path: Path, data: bytes | str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(data, bytes):
        path.write_bytes(data)
    else:
        path.write_text(data, encoding="utf-8", newline="\n")
    return path


def _init_synthetic_repo(tmp_path: Path, name: str = "synth_repo") -> Path:
    repo = tmp_path / name
    repo.mkdir(parents=True, exist_ok=True)
    _run_git(repo, "init")
    _write(repo / "README.md", "# Synthetic Repo\n")
    _run_git(repo, "add", "README.md")
    _run_git(repo, "commit", "-m", "initial commit")
    return repo


def _run_cli(repo: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, "-B", "-X", "utf8", str(TOOL_PATH), "--repo", str(repo), *extra_args]
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")


def test_immutable_and_dynamic_whitelist_preservation_in_synthetic_repo(tmp_path: Path) -> None:
    repo = _init_synthetic_repo(tmp_path, "whitelist_repo")

    # All 9 immutable protected targets (intentionally UNTRACKED to prove whitelist protects them).
    immutable_files = [
        "docs/audit/a.md",
        "docs/audit2/core.md",
        "docs/audit3/nested/report.md",
        "docs/screenshots/shot.png",
        "docs/screenshots-extra/preview.png",
        "docs/soak/2026-11-01-soak.md",
        "docs/history/timeline.md",
        "docs/review/notes.md",
        "docs/v115-external-test.md",
        "docs/dy_service_memory.md",
        "docs/http-cookies.html",
        "docs/readme.txt",
    ]
    for rel in immutable_files:
        _write(repo / rel, f"immutable:{rel}\n")

    # Dynamically referenced docs paths inside tests/ and tools/, including files
    # located inside bloat directories (docs/notes/ and docs/handoff/).
    _write(
        repo / "tests" / "test_sample_refs.py",
        (
            'from pathlib import Path\n'
            'import os\n'
            'ROOT = Path(__file__).resolve().parents[1]\n'
            'PINNED_NOTE = "docs/notes/pinned-by-test.md"\n'
            'PINNED_HANDOFF = ROOT / "docs" / "handoff" / "pinned-dir" / "keep.md"\n'
            'JOINED_DOC = os.path.join(str(ROOT), "docs", "custom-tool-doc.md")\n'
            'def check(kw: str) -> str:\n'
            '    return f"docs/v115-external-test.md missing keyword: {kw}"\n'
        ),
    )
    _write(
        repo / "tests" / "README.md",
        "See [cap report](../docs/bulk-capacity-v9.9.md) for details.\n",
    )
    _write(
        repo / "tools" / "sample_helper.py",
        (
            'from pathlib import Path\n'
            'def copy_notes(repo: Path) -> Path:\n'
            '    return repo / "docs" / "notes"\n'
        ),
    )

    dynamic_protected_files = [
        "docs/notes/pinned-by-test.md",
        "docs/handoff/pinned-dir/keep.md",
        "docs/custom-tool-doc.md",
        "docs/bulk-capacity-v9.9.md",
    ]
    for rel in dynamic_protected_files:
        _write(repo / rel, f"dynamic:{rel}\n")

    # Untracked bloat files that SHOULD be reclaimed.
    bloat_files = {
        "docs/handoff/temp-dump.md": b"A" * 4096,
        "docs/handoff/nested/old-session.txt": b"B" * 2048,
        "docs/notes/unreferenced-scratch.md": b"C" * 1024,
    }
    for rel, payload in bloat_files.items():
        _write(repo / rel, payload)

    # 1) Default CLI invocation is dry-run and deletes nothing.
    dry_json = tmp_path / "dry.json"
    proc_dry = _run_cli(repo, "--json-out", str(dry_json))
    assert proc_dry.returncode == 0, proc_dry.stderr
    dry_data = json.loads(dry_json.read_text(encoding="utf-8"))
    assert dry_data["mode"] == "dry-run"
    assert dry_data["summary"]["bloat_file_count"] == len(bloat_files)
    assert dry_data["summary"]["bloat_bytes"] == sum(len(v) for v in bloat_files.values())
    assert dry_data["summary"]["reclaimed_file_count"] == 0
    assert dry_data["summary"]["reclaimed_bytes"] == 0
    assert "docs/notes/pinned-by-test.md" in dry_data["protections"]["dynamic_whitelist_paths"]
    assert "docs/handoff/pinned-dir/keep.md" in dry_data["protections"]["dynamic_whitelist_paths"]
    assert "docs/custom-tool-doc.md" in dry_data["protections"]["dynamic_whitelist_paths"]
    assert "docs/bulk-capacity-v9.9.md" in dry_data["protections"]["dynamic_whitelist_paths"]
    # Bare bloat root from tools/sample_helper.py must NOT blanket-whitelist docs/notes/.
    assert "docs/notes" not in dry_data["protections"]["dynamic_whitelist_paths"]
    # Error f-string sentence must extract clean path, never whitespace text.
    assert not any("missing keyword" in p for p in dry_data["protections"]["dynamic_whitelist_paths"])
    for rel in bloat_files:
        assert (repo / rel).is_file()

    # 2) Apply mode removes ONLY unreferenced bloat and preserves all whitelisted docs.
    apply_json = tmp_path / "apply.json"
    proc_apply = _run_cli(repo, "--apply", "--json-out", str(apply_json))
    assert proc_apply.returncode == 0, proc_apply.stderr
    apply_data = json.loads(apply_json.read_text(encoding="utf-8"))
    assert apply_data["mode"] == "apply"
    assert apply_data["summary"]["reclaimed_file_count"] == len(bloat_files)
    assert apply_data["summary"]["reclaimed_bytes"] == sum(len(v) for v in bloat_files.values())
    assert apply_data["summary"]["whitelist_protected_in_bloat_scope"] == 2
    assert apply_data["summary"]["error_count"] == 0

    for rel in (*immutable_files, *dynamic_protected_files):
        assert (repo / rel).is_file(), f"whitelisted file was unexpectedly deleted: {rel}"
    for rel in bloat_files:
        assert not (repo / rel).exists(), f"bloat file was not deleted: {rel}"
    assert not (repo / "docs" / "handoff" / "nested").exists()
    assert (repo / "docs" / "handoff" / "pinned-dir").is_dir()
    assert (repo / "docs" / "notes").is_dir()


def test_tracked_file_hard_preservation_even_inside_bloat_dirs(tmp_path: Path) -> None:
    repo = _init_synthetic_repo(tmp_path, "tracked_repo")

    tracked_in_bloat = [
        "docs/notes/v0.66-变更笔记.md",
        "docs/handoff/tracked-snapshot.md",
        "Microsoft/tracked-config.txt",
        "pkg/__pycache__/tracked.pyc",
        ".ruff_cache/tracked-meta.json",
    ]
    for rel in tracked_in_bloat:
        _write(repo / rel, f"tracked:{rel}\n")
    _run_git(repo, "add", *tracked_in_bloat)
    _run_git(repo, "commit", "-m", "track files inside bloat dirs")

    # Also test a staged-but-uncommitted file (still reported by git ls-files).
    staged_rel = "docs/notes/staged-note.md"
    _write(repo / staged_rel, "staged content\n")
    _run_git(repo, "add", staged_rel)

    untracked_bloat = {
        "docs/notes/untracked-bloat.md": b"x" * 1500,
        "docs/handoff/untracked-dump.log": b"y" * 2500,
        "Microsoft/Windows/PowerShell/ModuleAnalysisCache": b"z" * 3000,
        "pkg/__pycache__/untracked.cpython-312.pyc": b"\x00" * 512,
        ".ruff_cache/0.5/entry": b"r" * 256,
        ".pytest_cache/v/cache/nodeids": b"[]" * 100,
        "pkg/orphan.pyc": b"\x01" * 128,
        "pkg/orphan.pyo": b"\x02" * 64,
    }
    for rel, payload in untracked_bloat.items():
        _write(repo / rel, payload)

    out_json = tmp_path / "tracked_apply.json"
    proc = _run_cli(repo, "--apply", "--json-out", str(out_json))
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))

    expected_tracked_protected = sorted([*tracked_in_bloat, staged_rel])
    assert data["protections"]["tracked_protected_in_bloat_scope"] == expected_tracked_protected
    assert data["summary"]["tracked_in_bloat_scope_protected"] == len(expected_tracked_protected)
    assert data["summary"]["reclaimed_file_count"] == len(untracked_bloat)
    assert data["summary"]["reclaimed_bytes"] == sum(len(v) for v in untracked_bloat.values())
    assert data["summary"]["reclaimed_mb"] == rsa.bytes_to_mb(sum(len(v) for v in untracked_bloat.values()))

    for rel in expected_tracked_protected:
        assert (repo / rel).is_file(), f"tracked file must never be deleted: {rel}"
    for rel in untracked_bloat:
        assert not (repo / rel).exists(), f"untracked bloat should be removed: {rel}"

    # Empty bloat subdirs removed, while dirs still holding tracked files stay intact.
    assert not (repo / "Microsoft" / "Windows").exists()
    assert not (repo / ".pytest_cache").exists()
    assert not (repo / ".ruff_cache" / "0.5").exists()
    assert (repo / "Microsoft").is_dir()
    assert (repo / "docs" / "notes").is_dir()
    assert (repo / "docs" / "handoff").is_dir()


def test_quarantined_files_never_deleted_or_touched(tmp_path: Path) -> None:
    repo = _init_synthetic_repo(tmp_path, "quarantine_repo")

    # Track cozone/__main__.py and cozone/gui/app.py, then make them dirty.
    _write(repo / "cozone" / "__main__.py", "# v1\n")
    _write(repo / "cozone" / "gui" / "app.py", "# v1\n")
    _run_git(repo, "add", "cozone/__main__.py", "cozone/gui/app.py")
    _run_git(repo, "commit", "-m", "add app entrypoints")

    _write(repo / "cozone" / "__main__.py", "# dirty local work\n")
    _write(repo / "cozone" / "gui" / "app.py", "# dirty gui work\n")
    # Leave cozone/core/remote_agent.py untracked (matches quarantined condition).
    _write(repo / "cozone" / "core" / "remote_agent.py", "# untracked agent\n")

    # Non-bloat untracked files (including non-root Microsoft dir) must never be touched.
    _write(repo / "交接文件.md", "keep handoff summary\n")
    _write(repo / "cozone" / "Microsoft" / "keep.txt", "nested non-root microsoft\n")

    # Real bloat files.
    _write(repo / "docs" / "handoff" / "dump.bin", b"\xaa" * (1024 * 64))
    _write(repo / "Microsoft" / "PowerShell" / "cache.dat", b"\xbb" * 1024)
    _write(repo / "cozone" / "__pycache__" / "mod.cpython-312.pyc", b"\xcc" * 512)

    preserve_paths = [
        repo / "cozone" / "__main__.py",
        repo / "cozone" / "gui" / "app.py",
        repo / "cozone" / "core" / "remote_agent.py",
        repo / "交接文件.md",
        repo / "cozone" / "Microsoft" / "keep.txt",
    ]
    before_snapshots = {
        p: (p.read_bytes(), p.lstat().st_mtime_ns) for p in preserve_paths
    }

    out_json = tmp_path / "quarantine_apply.json"
    proc = _run_cli(repo, "--apply", "--json-out", str(out_json))
    assert proc.returncode == 0, proc.stderr
    data = json.loads(out_json.read_text(encoding="utf-8"))

    assert data["summary"]["quarantined_present_skipped"] == 3
    assert data["summary"]["reclaimed_file_count"] == 3
    assert data["summary"]["reclaimed_bytes"] == (1024 * 64) + 1024 + 512
    assert not (repo / "Microsoft").exists()
    assert not (repo / "docs" / "handoff").exists()
    assert not (repo / "cozone" / "__pycache__").exists()

    for p, (orig_bytes, orig_mtime) in before_snapshots.items():
        assert p.is_file(), f"protected/quarantined file missing: {p}"
        assert p.read_bytes() == orig_bytes
        assert p.lstat().st_mtime_ns == orig_mtime


def test_cli_edge_cases_readonly_bloat_fail_closed_and_idempotent(tmp_path: Path) -> None:
    # 1) Fail-closed on non-git directory.
    non_git = tmp_path / "not_a_repo"
    bloat = _write(non_git / "docs" / "handoff" / "keep_on_error.md", "must not delete")
    proc_fail = _run_cli(non_git, "--apply")
    assert proc_fail.returncode == 2
    assert bloat.is_file()

    # 2) Mutually exclusive --dry-run and --apply rejected by CLI parser.
    repo = _init_synthetic_repo(tmp_path, "edge_repo")
    proc_conflict = _run_cli(repo, "--dry-run", "--apply")
    assert proc_conflict.returncode != 0

    # 3) Read-only bloat file is still cleanly removed under --apply, and second run is idempotent.
    ro_file = _write(repo / "docs" / "handoff" / "readonly.log", b"R" * (1024 * 1024))
    os.chmod(ro_file, stat.S_IREAD)
    try:
        out1 = tmp_path / "run1.json"
        proc1 = _run_cli(repo, "--apply", "--json-out", str(out1))
        assert proc1.returncode == 0, proc1.stderr
        d1 = json.loads(out1.read_text(encoding="utf-8"))
        assert d1["summary"]["reclaimed_file_count"] == 1
        assert d1["summary"]["reclaimed_bytes"] == 1024 * 1024
        assert d1["summary"]["reclaimed_mb"] == 1.0
        assert "1.00 MB" in proc1.stdout
        assert not ro_file.exists()

        out2 = tmp_path / "run2.json"
        proc2 = _run_cli(repo, "--apply", "--json-out", str(out2))
        assert proc2.returncode == 0, proc2.stderr
        d2 = json.loads(out2.read_text(encoding="utf-8"))
        assert d2["summary"]["reclaimed_file_count"] == 0
        assert d2["summary"]["reclaimed_bytes"] == 0
        assert d2["summary"]["reclaimed_mb"] == 0.0
    finally:
        if ro_file.exists():
            os.chmod(ro_file, stat.S_IWRITE | stat.S_IREAD)


def test_gitignore_rules_and_tracked_files_preserved(tmp_path: Path) -> None:
    gi_path = REPO_ROOT / ".gitignore"
    gi_text = gi_path.read_text(encoding="utf-8")
    lines = {line.strip() for line in gi_text.splitlines() if line.strip() and not line.strip().startswith("#")}
    for required in ("docs/handoff/", "docs/notes/", "/Microsoft/", "*.part", ".ruff_cache/"):
        assert required in lines, f"Missing required .gitignore rule: {required}"

    # Verify rules in an isolated synthetic git repo using exact repo .gitignore (no external info/exclude).
    repo = _init_synthetic_repo(tmp_path, "gi_test_repo")
    _write(repo / ".gitignore", gi_text)

    should_ignore = [
        "docs/handoff/session.md",
        "docs/notes/scratch.md",
        "Microsoft/Windows/PowerShell/ModuleAnalysisCache",
        "download.mp4.part",
        "sub/nested/video.part",
        ".ruff_cache/0.5/index",
    ]
    for rel in should_ignore:
        chk = subprocess.run(
            [_git_exe(), "-C", str(repo), "check-ignore", "--no-index", rel],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert chk.returncode == 0, f"Expected .gitignore to ignore {rel}"

    should_not_ignore = [
        "cozone/Microsoft/keep.txt",
        "docs/audit2/core.md",
        "docs/v114-external-test.md",
        "docs/dy_service_memory.md",
        "docs/readme.txt",
    ]
    for rel in should_not_ignore:
        chk = subprocess.run(
            [_git_exe(), "-C", str(repo), "check-ignore", "--no-index", rel],
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert chk.returncode == 1, f"Expected .gitignore NOT to ignore {rel}"

    # Verify tracked docs/notes/ files in real REPO_ROOT remain tracked.
    ls_notes = _run_git(REPO_ROOT, "ls-files", "docs/notes/")
    tracked_notes = [ln for ln in ls_notes.stdout.splitlines() if ln.strip()]
    assert len(tracked_notes) >= 13


def test_zero_forbidden_disclosure_and_privacy_gate_on_owned_files(tmp_path: Path) -> None:
    owned_files = [
        REPO_ROOT / "tools" / "repo_slim_audit.py",
        REPO_ROOT / ".gitignore",
        REPO_ROOT / "tests" / "test_v115_s08_repo_slimming.py",
    ]
    for path in owned_files:
        text = path.read_text(encoding="utf-8")
        assert release_gate.FORBIDDEN_DISCLOSURE_RE.search(text) is None, f"Forbidden disclosure word in {path.name}"

    staging = tmp_path / "privacy_stage"
    for path in owned_files:
        rel = path.relative_to(REPO_ROOT)
        _write(staging / rel, path.read_bytes())

    proc = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", str(PRIVACY_GATE_PATH), "--tree", str(staging)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, f"privacy_gate failed:\nstdout={proc.stdout}\nstderr={proc.stderr}"
    assert "privacy gate: 0 hits" in proc.stdout


def test_real_worktree_and_cz93_readonly_dry_run(tmp_path: Path) -> None:
    # 1) Read-only dry-run against current worktree (verifying self-exclusion keeps
    #    docs/handoff and docs/notes out of dynamic whitelist).
    wt_json = tmp_path / "wt_dry.json"
    proc_wt = _run_cli(REPO_ROOT, "--dry-run", "--json-out", str(wt_json))
    assert proc_wt.returncode == 0, proc_wt.stderr
    wt_data = json.loads(wt_json.read_text(encoding="utf-8"))
    assert wt_data["mode"] == "dry-run"
    assert wt_data["summary"]["reclaimed_file_count"] == 0
    assert wt_data["summary"]["error_count"] == 0
    assert set(rsa.IMMUTABLE_PROTECTED_PATTERNS).issubset(
        set(wt_data["protections"]["immutable_whitelist_patterns"])
    )
    dyn_wt = set(wt_data["protections"]["dynamic_whitelist_paths"])
    assert "docs/audit2/core.md" in dyn_wt
    assert "docs/dy_service_memory.md" in dyn_wt
    assert "docs/v115-external-test.md" in dyn_wt
    assert "docs/ebook-sources-audit-2026.md" in dyn_wt
    assert "docs/handoff" not in dyn_wt
    assert "docs/notes" not in dyn_wt

    # 2) Read-only dry-run against real D:/cz93 repository (when present on host).
    real_cz93 = Path("D:/cz93")
    if not (real_cz93 / ".git").exists():
        pytest.skip("D:/cz93 repository not present on this host")

    quarantine_before: dict[Path, tuple[int, int]] = {}
    for q_rel in rsa.QUARANTINED_FILES:
        qp = real_cz93 / Path(q_rel)
        if qp.exists():
            st = qp.lstat()
            quarantine_before[qp] = (st.st_size, st.st_mtime_ns)

    cz_json = tmp_path / "cz93_dry.json"
    proc_cz = _run_cli(real_cz93, "--dry-run", "--json-out", str(cz_json))
    assert proc_cz.returncode == 0, proc_cz.stderr
    cz_data = json.loads(cz_json.read_text(encoding="utf-8"))

    assert cz_data["mode"] == "dry-run"
    assert cz_data["summary"]["reclaimed_file_count"] == 0
    assert cz_data["summary"]["reclaimed_bytes"] == 0
    assert cz_data["summary"]["error_count"] == 0
    assert cz_data["summary"]["tracked_file_count"] >= 2000
    assert cz_data["summary"]["tracked_in_bloat_scope_protected"] >= 13
    assert cz_data["summary"]["quarantined_present_skipped"] == 3

    candidate_paths = {item["path"] for item in cz_data["candidates"]}
    for q_rel in rsa.QUARANTINED_FILES:
        assert q_rel not in candidate_paths
    for tracked_note in cz_data["protections"]["tracked_protected_in_bloat_scope"]:
        assert tracked_note not in candidate_paths
    assert "交接文件.md" not in candidate_paths

    # Verify zero filesystem mutation on quarantined files in D:/cz93.
    for qp, (sz, mtime) in quarantine_before.items():
        st_after = qp.lstat()
        assert (st_after.st_size, st_after.st_mtime_ns) == (sz, mtime)
