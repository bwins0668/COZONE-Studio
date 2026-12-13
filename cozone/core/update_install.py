"""Windows update installer core: swap in a verified staged copy with progress, shortcut and relaunch.

The application downloads, verifies and self-checks a release into the staging folder, writes an
``InstallPlan`` beside it and starts the *staged* ``COZONE.exe --apply-update <plan>``. That process
shows a small installer window (``cozone.gui.update_installer``) and runs ``run_install`` here:

1. wait for the old application to exit;
2. move the current install folder aside (``<dir>.rollback-<ts>``), retrying while files are released;
3. copy the staged files in (byte progress), keep user-customised source files;
4. verify the main program, create / repair the desktop shortcut (on by default);
5. start the new version.

Any failure before the final step restores the previous folder untouched.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import threading
import time
from typing import Callable, Iterable

from . import desktop_shortcut

PLAN_NAME = "install-plan.json"
READY_NAME = "install-ready"
LOG_NAME = "install.log"
_SAFE_VERSION_RE = re.compile(r"^[0-9][0-9A-Za-z._+\-]{0,63}$")
_DETACHED_PROCESS = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
_CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)
_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
_STILL_ACTIVE = 259

ProgressFn = Callable[[str, int, str], None]  # (step, percent 0-100, message)


class InstallError(RuntimeError):
    """The update could not be installed; the previous version is in place."""


@dataclass
class InstallPlan:
    version: str
    staged_dir: str
    target_dir: str
    mode: str = "portable"  # portable (in place) | standard (versioned install folder)
    previous_exe: str = ""
    wait_pid: int = 0
    preserved_files: list[str] = field(default_factory=list)
    create_shortcut: bool = True
    shortcut_args: str = ""
    desktop_dir: str = ""
    theme: str = ""

    @property
    def target_exe(self) -> Path:
        return Path(self.target_dir) / "COZONE.exe"

    def to_json(self) -> str:
        return json.dumps(asdict(self), ensure_ascii=False, indent=1)

    @classmethod
    def from_dict(cls, data: dict) -> "InstallPlan":
        if not isinstance(data, dict):
            raise InstallError("安装计划格式无效")
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        kwargs = {k: v for k, v in data.items() if k in known}
        try:
            plan = cls(**kwargs)
        except TypeError as exc:
            raise InstallError(f"安装计划缺少字段：{exc}") from exc
        plan.wait_pid = int(plan.wait_pid or 0)
        plan.create_shortcut = bool(plan.create_shortcut)
        plan.preserved_files = [str(p) for p in (plan.preserved_files or [])]
        return plan


def write_plan(plan: InstallPlan, folder: Path) -> Path:
    path = Path(folder) / PLAN_NAME
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(plan.to_json(), encoding="utf-8")
    os.replace(tmp, path)
    ready = Path(folder) / READY_NAME
    try:
        ready.unlink()
    except OSError:
        pass
    return path


def load_plan(path: Path) -> InstallPlan:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(f"无法读取安装计划：{exc}") from exc
    plan = InstallPlan.from_dict(data)
    validate_plan(plan)
    return plan


def validate_plan(plan: InstallPlan, *, installer_exe: Path | None = None) -> None:
    """Refuse a plan that does not describe exactly one staged copy replacing one install folder."""
    if not _SAFE_VERSION_RE.fullmatch(str(plan.version or "")):
        raise InstallError(f"安装计划版本号无效：{plan.version!r}")
    if plan.mode not in ("portable", "standard"):
        raise InstallError(f"安装计划模式无效：{plan.mode!r}")
    staged = Path(plan.staged_dir)
    target = Path(plan.target_dir)
    if not staged.is_absolute() or not target.is_absolute():
        raise InstallError("安装计划路径必须是绝对路径")
    if staged.is_symlink() or not (staged / "COZONE.exe").is_file():
        raise InstallError(f"新版本文件不完整：{staged}")
    if target.name.lower() != "cozone" and plan.mode == "standard":
        raise InstallError(f"安装目录无效：{target}")
    if desktop_shortcut.same_path(staged, target):
        raise InstallError("新版本暂存目录与安装目录相同")
    try:
        Path(os.path.abspath(target)).relative_to(os.path.abspath(staged))
        raise InstallError("安装目录不能位于暂存目录内")
    except ValueError:
        pass
    try:
        Path(os.path.abspath(staged)).relative_to(os.path.abspath(target))
        raise InstallError("暂存目录不能位于安装目录内")
    except ValueError:
        pass
    if installer_exe is not None and not desktop_shortcut.same_path(Path(installer_exe).parent, staged):
        raise InstallError("安装程序与安装计划不匹配")


def process_alive(pid: int) -> bool:
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
    except OSError:
        return False
    return True


def end_process_tree(pid: int) -> bool:
    """Force the old instance (and its helper processes) to exit; only ever this one PID."""
    if pid <= 0 or pid == os.getpid():
        return False
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                capture_output=True,
                timeout=15,
                check=False,
                creationflags=_CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return not process_alive(pid)
    try:
        os.kill(int(pid), 9)
    except OSError:
        return False
    return True


def _tree_size(root: Path) -> tuple[int, int]:
    files = 0
    total = 0
    for dirpath, _dirs, names in os.walk(root):
        for name in names:
            try:
                total += (Path(dirpath) / name).stat().st_size
                files += 1
            except OSError:
                continue
    return files, total


def _retry(action: Callable[[], None], *, attempts: int, delay: float, on_wait: Callable[[int], None] | None = None) -> None:
    last: OSError | None = None
    for attempt in range(max(1, attempts)):
        try:
            action()
            return
        except OSError as exc:
            last = exc
            if attempt + 1 < attempts:
                if on_wait is not None:
                    on_wait(attempt + 1)
                time.sleep(delay)
    assert last is not None
    raise last


def _safe_rel(raw: str) -> Path | None:
    rel = str(raw or "").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel):
        return None
    parts = [p for p in rel.split("/")]
    if any(p in ("", ".", "..") for p in parts):
        return None
    return Path(*parts)


@dataclass
class InstallResult:
    target_exe: Path
    shortcut: desktop_shortcut.ShortcutResult | None
    launched: bool
    rolled_back: bool = False


class _Log:
    def __init__(self, path: Path | None):
        self._path = path

    def __call__(self, msg: str) -> None:
        if self._path is None:
            return
        try:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
        except OSError:
            pass


def run_install(
    plan: InstallPlan,
    progress: ProgressFn | None = None,
    *,
    alive: Callable[[int], bool] = process_alive,
    wait_timeout: float = 120.0,
    retry_attempts: int = 40,
    retry_delay: float = 0.5,
    launch: bool = True,
    launcher: Callable[..., None] | None = None,
    shortcut_fn: Callable[..., desktop_shortcut.ShortcutResult] = desktop_shortcut.ensure_desktop_shortcut,
    stop_event: threading.Event | None = None,
    copy_file: Callable[[Path, Path], object] = shutil.copy2,
    log_path: Path | None = None,
    timestamp: str | None = None,
) -> InstallResult:
    """Install ``plan`` (see module docstring); raise ``InstallError`` with the previous version restored."""
    validate_plan(plan)
    log = _Log(log_path)

    def emit(step: str, pct: int, msg: str) -> None:
        log(f"[{step}] {pct}% {msg}")
        if progress is not None:
            progress(step, max(0, min(100, int(pct))), msg)

    staged = Path(plan.staged_dir)
    target = Path(plan.target_dir)
    target_exe = plan.target_exe
    log(f"install v{plan.version} mode={plan.mode} staged={staged} target={target}")

    # 1. wait for the old instance
    if plan.wait_pid > 0 and alive(plan.wait_pid):
        emit("wait", 2, "等待旧版本退出…")
        deadline = time.monotonic() + max(0.0, wait_timeout)
        while alive(plan.wait_pid):
            if stop_event is not None and stop_event.is_set():
                raise InstallError("安装已取消，旧版本保持不变")
            if time.monotonic() >= deadline - 1e-6:
                raise InstallError("旧版本仍在运行，未能开始安装（可点击结束旧进程后重试）")
            time.sleep(0.25)
    emit("wait", 8, "旧版本已退出")

    ts = re.sub(r"[^0-9A-Za-z_-]", "", str(timestamp or time.strftime("%Y%m%d%H%M%S"))) or "0"
    rollback = target.parent / f"{target.name}.rollback-{ts}"
    n = 1
    while rollback.exists():
        rollback = target.parent / f"{target.name}.rollback-{ts}-{n}"
        n += 1

    moved_old = False
    created_target = False
    try:
        # 2. move the current folder aside (files of the old instance may still be closing)
        if target.exists():
            emit("backup", 10, "正在备份当前版本…")

            def _wait_msg(attempt: int) -> None:
                emit("backup", 10, f"等待文件释放…（第 {attempt} 次重试）")

            _retry(lambda: os.replace(target, rollback), attempts=retry_attempts, delay=retry_delay, on_wait=_wait_msg)
            moved_old = True
            log(f"moved old install to {rollback}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)

        # 3. copy the new files with byte progress
        files, total = _tree_size(staged)
        done = 0
        copied = 0
        emit("copy", 15, f"正在复制新版本文件（0/{files}）…")
        target.mkdir(parents=True, exist_ok=False)
        created_target = True
        last_emit = 0.0
        for dirpath, dirnames, names in os.walk(staged):
            dirnames.sort()
            rel_dir = Path(dirpath).relative_to(staged)
            (target / rel_dir).mkdir(parents=True, exist_ok=True)
            for name in sorted(names):
                if stop_event is not None and stop_event.is_set():
                    raise InstallError("安装已取消，已恢复原版本")
                src = Path(dirpath) / name
                dst = target / rel_dir / name
                copy_file(src, dst)
                copied += 1
                try:
                    done += src.stat().st_size
                except OSError:
                    pass
                now = time.monotonic()
                if now - last_emit >= 0.1 or copied == files:
                    last_emit = now
                    pct = 15 + int(75 * done / total) if total > 0 else 90
                    emit("copy", pct, f"正在复制新版本文件（{copied}/{files}）…")

        # keep user-customised source files from the replaced folder (or the old versioned folder)
        sources: list[Path] = []
        if moved_old:
            sources.append(rollback)
        if plan.previous_exe:
            sources.append(Path(plan.previous_exe).parent)
        kept: list[str] = []
        for raw in plan.preserved_files:
            rel = _safe_rel(raw)
            if rel is None:
                continue
            for base in sources:
                src = base / rel
                dst = target / rel
                if src.is_symlink() or not src.is_file():
                    continue
                if base != rollback and dst.exists():
                    continue
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                kept.append(rel.as_posix())
                break
        emit("verify", 92, "正在检查新版本…" if not kept else f"已保留自定义来源（{len(kept)} 个），正在检查新版本…")
        if target_exe.is_symlink() or not target_exe.is_file():
            raise InstallError("新版本缺少主程序，已恢复原版本")
    except BaseException as exc:
        log(f"failed: {exc!r}")
        restored = False
        if created_target and target.exists():
            shutil.rmtree(target, ignore_errors=True)
        if moved_old and rollback.exists():
            try:
                _retry(lambda: os.replace(rollback, target), attempts=retry_attempts, delay=retry_delay)
                restored = True
            except OSError as rb_exc:
                raise InstallError(f"安装失败（{exc}），且未能恢复原版本：{rb_exc}。原版本保存在 {rollback}") from exc
        if isinstance(exc, InstallError):
            if restored and "恢复" not in str(exc):
                raise InstallError(f"{exc}（已恢复原版本）") from exc
            raise
        if isinstance(exc, (KeyboardInterrupt, SystemExit)):
            raise
        suffix = "，已恢复原版本" if restored else ""
        raise InstallError(f"安装失败：{exc}{suffix}") from exc

    if moved_old:
        shutil.rmtree(rollback, ignore_errors=True)

    # 4. desktop shortcut (default on; an unticked box is remembered so the new version respects it)
    desktop_shortcut.set_shortcut_opt_out(target, not plan.create_shortcut)
    shortcut = None
    if plan.create_shortcut:
        emit("shortcut", 95, "正在创建桌面快捷方式…")
        shortcut = shortcut_fn(
            target_exe,
            args=plan.shortcut_args,
            previous_exe=Path(plan.previous_exe) if plan.previous_exe else None,
            allow_secondary=True,
            desktop=Path(plan.desktop_dir) if plan.desktop_dir else None,
        )
        log(f"shortcut: {shortcut}")

    # 5. start the new version
    launched = False
    if launch:
        emit("launch", 98, "安装完成，正在启动新版本…")
        invoke_launcher(launcher or launch_program, target_exe, target, plan_launch_args(plan))
        launched = True
    emit("done", 100, "安装完成")
    return InstallResult(target_exe=target_exe, shortcut=shortcut, launched=launched)


def plan_launch_args(plan: InstallPlan) -> list[str]:
    """Command-line arguments to forward when starting the installed (or previous) program."""
    raw = str(plan.shortcut_args or "").strip()
    if not raw:
        return []
    try:
        return shlex.split(raw)
    except ValueError:
        return [raw]


def invoke_launcher(fn: Callable[..., None], exe: Path, cwd: Path, args: Iterable[str] = ()) -> None:
    arg_list = list(args)
    if not arg_list:
        fn(exe, cwd)
        return
    try:
        params = list(inspect.signature(fn).parameters.values())
        accepts_three = len(params) >= 3 or any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
    except (TypeError, ValueError):
        accepts_three = True
    if accepts_three:
        fn(exe, cwd, arg_list)
    else:
        fn(exe, cwd)


def launch_program(exe: Path, cwd: Path, args: Iterable[str] = ()) -> None:
    flags = (_DETACHED_PROCESS | _CREATE_NEW_PROCESS_GROUP) if os.name == "nt" else 0
    subprocess.Popen([str(exe), *args], cwd=str(cwd), creationflags=flags, close_fds=True)


def mark_ready(plan_path: Path) -> None:
    """Tell the waiting application that the installer window is up (it may exit now)."""
    try:
        (Path(plan_path).parent / READY_NAME).write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass


def installer_exe_for(plan: InstallPlan) -> Path:
    return Path(plan.staged_dir) / "COZONE.exe"


def running_from_staging() -> bool:
    exe = Path(sys.executable)
    return exe.name.lower() == "cozone.exe" and exe.parent.parent.name.lower() == "extracted"
