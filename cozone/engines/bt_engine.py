"""BT / 磁力 (v0.14): one libtorrent 2.0.15 session per task, inside the task's ``--worker`` (contract C3).

* The task: ``spec.url`` is its magnet link (a dropped .torrent is a task of its magnet; the file is
  ``torrent_meta.torrent_path(ident)`` or ``options.bt['torrent']``); ``spec.out_dir`` is the BT root the torrent is
  pinned to, ``spec.options.bt`` its options (``models.BT_KEPT`` / ``BT_LIMIT_KEYS``; None for ``--cli``: the default
  settings).  At the first start the root and the ``.incomplete`` folder go into the state file.
* The flow: metadata (a magnet: from the peers, kept as ``bt\\torrents\\<ident>.torrent``) -> the 保留空间 check ->
  download into ``<root>\\.incomplete\\<ident 前 16 位>`` (sparse files, the safe layout of engines/bt_safety.py,
  only the chosen files) -> every piece verified by libtorrent -> the upload stops at once (no seeding) -> the move
  to ``<root>\\<名字>`` (「 (2)」 on a clash) -> the 「来自网络」 mark on risky files -> a ``file`` event per file ->
  ``transfer`` 'finished'.  The scheduler then says 「完成：12 个文件，23.4 GB（上传 180 MB）」.  What was fetched of
  files deselected after they had started stays in the .incomplete folder (logged; 维护 lists it), never deleted here.
* Events: ``transfer`` from the status loop (twice a second; the emitter sends at most one a second and a heartbeat
  every 30 s - the status comes from libtorrent itself, so a hung session sends nothing and the watchdog ends it),
  ``file`` events only after the final move, a few ``log`` lines at state changes.
* Stops (``em.control``: 暂停 / 取消 / 退出 / 重新开始, EOF of the control channel = 退出): the loop sleeps in
  libtorrent's wait for alerts and looks at ``em.control`` after every wake (at most half a second); the resume data
  is saved (blocks of unfinished pieces included), the session is torn down inside ``run``, then ``StopRequested`` -
  no error, no ``done`` here.  Resume data is also saved every 30 s, so a
  crash or a taskkill costs at most about 30 s of data; a resumed torrent is not checked again in full.
* Ends: 30 minutes (``meta_minutes``) without metadata or 60 minutes (``stall_minutes``, 0 = wait) without any
  progress -> PERMANENT (FAILED, 「重试」 by hand; BT failures are never a platform failure); the 保留空间 check (at the
  start, after the metadata, every 5 s) -> ``DiskFullError`` with ``MediaDownloader``'s text, the scheduler's disk gate
  waits; libtorrent's file errors -> this machine's problems (engines/bt_storage.py); a magnet whose metadata is over
  10 MB (libtorrent says so only in its peer log, read while the metadata is awaited) -> PERMANENT 「种子信息超过
  10 MB…」 ``META_BIG_WAIT`` seconds after a peer said so.
* 「校验 N%」: while libtorrent checks the files, ``done`` of the transfer is the check's own progress.
* ``--dry-run``: a .torrent's files and sizes are listed, nothing is written; a magnet never joins a swarm.
* While downloading the PC does not go to sleep by itself (``keep_awake``, ES_SYSTEM_REQUIRED), released at the end.

``bt_selftest(tmp, size)``: one transfer between two loopback sessions (G4's ``--native-probe bt``, a process without
PySide6)."""
from __future__ import annotations

# v0.44: the engine runs again behind the single-point policy gate (core/bt_policy.py); every execution entry
# still asks require_bt_available first (gate closed / libtorrent missing -> UnsupportedError, no native work).

import hashlib
import ipaddress
import os
import re
import shutil
import time
from pathlib import Path
from typing import Optional

from ..core import torrent_meta as TM
from ..core.errors import PermanentError, TransientError
from ..core.events import Emitter, StopRequested
from ..core.models import TaskSpec
from ..core.task_state import size_text
from . import bt_safety, bt_session, bt_storage
from .base import Engine, is_dry_run

SELFTEST_SIZE = 64 * 1024 * 1024
MB = 1024 * 1024
STATUS_EVERY = 0.5                    # s between two status looks (the loop's sleep: em.control.wait)
RESUME_EVERY = 30.0                   # s between two saves of the resume data while it runs
ROOM_EVERY = 5.0                      # s between two 保留空间 checks while it downloads
PEERS_EVERY = 5.0                     # s between two looks at the peers (the hints)
NO_PEERS = 30.0                       # s without a connected peer: the hint, and 'stalled' while downloading
NO_PROGRESS = 60.0                    # s without new data while peers are connected: 'stalled'
META_DIAG_EVERY = 30.0                # s between metadata discovery observations even without a state change
META_DIAG_CHANGE = 10.0               # minimum gap when native discovery/error observations change
MINUTE = 60.0                         # (tests shorten the minutes of meta_minutes / stall_minutes)
RESUME_WAIT = 4.0                     # s to wait for libtorrent's resume data when stopping (the grace is 8 s)
PRIORITY = 4                          # libtorrent's default file priority (0 = not downloaded)
LIST_MAX = 200                        # files a dry run lists one by one in the log

BAD_MAGNET = "无效的磁力链接（没有有效的哈希），未下载任何内容"
META_TIMEOUT = "{n} 分钟内没有取到种子信息（没有可用的节点），已停止：可以右键「重试」"
STALL_NONE = "{n} 分钟没有任何可用的节点，已停止：可以右键「重试」"
STALL_SOME = "{n} 分钟没有任何进展（连上 {peers} 个节点，但缺的数据没有人有），已停止：可以右键「重试」"
WAITING = "没有可用的节点，继续等待…"
WAITING_SOME = "连上 {peers} 个节点，但缺的数据没有人有，继续等待…"
META_WAIT = "正在获取种子信息…"
CHECKING = "正在检查已下载的部分…"
SYNC_WARN = ("BT 保存位置在 {service} 同步的文件夹里（{path}）：下载的内容会被同步上传，"
             "建议在 BT 设置里换一个不同步的文件夹")
SYNC_WARN_ANY = ("BT 保存位置在一个云同步文件夹里（{path}）：下载的内容会被同步上传，"
                 "建议在 BT 设置里换一个不同步的文件夹")
WRONG_TORRENT = "种子文件和磁力链接对不上（哈希不同），未下载任何内容"
MOVE_FAILED = "下载完成，但移到保存位置失败（{err}）：已下载的数据保留，稍后自动再试"
UNREADABLE = "不是有效的种子文件（BT 引擎拒绝读取它），未下载任何内容"
NOTHING = "种子里没有可以保存的文件（只有填充文件或符号链接），未下载任何内容"
META_BIG_SEEN = "节点报告种子信息有 {size}，超过 10 MB 的上限，BT 引擎不会接收：{wait} 秒内仍然取不到就停止"
META_TOO_BIG = "种子信息超过 10 MB（节点报告 {size}），和超过 10 MB 的种子文件一样不予下载，未下载任何内容"
LEFTOVER = ("没选的文件已经下载的部分留在了 .incomplete 文件夹里（{n} 个文件，{size}）：可以在"
            "「维护 → 清理 → BT 未完成的数据」里移到回收站")
META_BIG_WAIT = 60.0                  # s a magnet still waits for its metadata after a peer said it is too big
# libtorrent says a metadata size above max_metadata_size only in its peer log
_TOO_BIG_RE = re.compile(r"metadata size too big: (\d+)")
TOO_LONG_HEAD = bt_safety.TOO_LONG.split("（", 1)[0]          # 「BT 保存位置的路径太长」


def keep_awake(on: bool) -> bool:
    """While a torrent downloads the PC does not go to sleep when idle (ES_SYSTEM_REQUIRED for this thread); off
    again at the end (and when the process exits)."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        flags = 0x80000000 | (0x00000001 if on else 0)          # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
        return bool(ctypes.windll.kernel32.SetThreadExecutionState(flags))
    except (OSError, AttributeError):
        return False


def _hash_hex(value) -> str:
    try:
        return str(value or "").lower().strip()
    except Exception:  # noqa: BLE001
        return ""


def _ident_of_hashes(ih) -> str:
    """The ident of a libtorrent ``info_hash_t`` (v1 when there is one)."""
    try:
        if ih.has_v1():
            return _hash_hex(ih.v1)
        if ih.has_v2():
            return "m" + _hash_hex(ih.v2)
    except Exception:  # noqa: BLE001
        pass
    return ""


def lt_index_map(info, ti) -> Optional[dict]:
    """Our index (``TorrentInfo.files``, a v1 list with its pad files, or a v2-only torrent's file tree without any)
    -> libtorrent's index of the same file (libtorrent pads every v2 file); None when the two lists do not match."""
    fs = ti.files()
    pad = int(fs.flag_pad_file)
    theirs = [j for j in range(fs.num_files()) if not int(fs.file_flags(j)) & pad]
    ours = [i for i, f in enumerate(info.files) if not f.pad]
    if len(theirs) != len(ours):
        return None
    out = {}
    for i, j in zip(ours, theirs, strict=True):
        if int(fs.file_size(j)) != int(info.files[i].size):
            return None
        out[i] = j
    return out


def _peer(s: str) -> Optional[tuple]:
    host, _, port = str(s or "").strip().rpartition(":")
    host = host.strip("[]")
    try:
        p = int(port)
    except ValueError:
        return None
    return (host, p) if host and 0 < p < 65536 else None


def _peers(values) -> list:
    """The IPv4 endpoints among ``values`` ('ip:port'); names and IPv6 addresses are left out (IPv4 only, and
    libtorrent takes no name here)."""
    out = []
    for s in values or ():
        ep = _peer(s) if isinstance(s, str) else None
        try:
            if ep is not None and ipaddress.ip_address(ep[0]).version == 4:
                out.append(ep)
        except ValueError:
            continue
    return out


def _shown(name) -> str:
    """A torrent's name as the task list and the log show it: control, zero-width and bidi characters as 「�」
    (``bt_safety.shown``; ZWNJ / ZWJ stay)."""
    return bt_safety.shown(name)


class _Run:
    """One attempt of one torrent (the engine's state; ``run`` drives it)."""

    def __init__(self, spec: TaskSpec, em: Emitter):
        from ..core.bt_policy import require_bt_available

        require_bt_available()
        self.spec, self.em = spec, em
        self.ident = TM.magnet_ident(spec.url)
        if not self.ident:
            raise PermanentError(BAD_MAGNET)
        self.magnet = TM.parse_magnet(spec.url)
        bt = spec.options.bt if isinstance(getattr(spec.options, "bt", None), dict) else None
        if bt is None:
            from ..core.settings import Settings

            bt = Settings().bt_limits()
        from ..core.resource_limits import ResourceLimitError, apply_bt_resource_limit

        try:
            bt = apply_bt_resource_limit(bt)
        except ResourceLimitError as exc:
            raise PermanentError(str(exc)) from exc
        self.bt = dict(bt)
        self.opts = bt_session.options(self.bt)
        self.root = os.path.abspath(str(spec.out_dir or "."))
        self.state = TM.load_state(self.ident)
        same_root = os.path.normcase(os.path.abspath(self.state.get("root") or "")) == os.path.normcase(self.root)
        inc = self.bt.get("incomplete") if isinstance(self.bt.get("incomplete"), str) else ""
        inc = inc or (self.state.get("incomplete") if same_root else "") or TM.incomplete_dir(self.root, self.ident)
        self.incomplete = os.path.abspath(inc)
        try:
            self.reserve = max(0, int(getattr(spec.options, "min_free_mb", 0) or 0)) * MB
        except (TypeError, ValueError):
            self.reserve = 0
        self.selection = self._selection()
        self.name = _shown(self.magnet.name) or self.state.get("name") or f"磁力 {self.ident[:16]}"
        self.info = None                # TorrentInfo once the metadata is known
        self.ti = None                  # libtorrent's reading of a known .torrent (before the session)
        self.layout = None
        self.map: dict = {}             # our file index -> libtorrent's
        self.wanted: list[int] = []     # our indices of the chosen files
        self.fetch: list[int] = []      # ... of those this attempt downloads (a finished torrent: the missing ones)
        self.final_top = ""             # the finished torrent's name below the root (state 'final')
        self.session = None
        self.handle = None
        self.metadata_upload_mode = False    # our temporary payload hold until a magnet's selection is safe
        self.discovery_peers = 0
        self.last_metadata_probe = float("-inf")
        self.last_metadata_diag = float("-inf")
        self.last_metadata_snapshot = None
        self.got = 0
        self.last_state = ""
        self.big_meta = 0               # the largest metadata size a peer named above libtorrent's limit (bytes)
        self.big_meta_at = 0.0
        self.repinned = False           # v0.14 review known (a): pinned to another root this start (``pin``)

    # ------------------------------------------------------------ options
    def _selection(self) -> Optional[list]:
        if "files" in self.bt:
            f = self.bt.get("files")
        else:
            f = self.state.get("files", self.magnet.select_only or None)
        if not isinstance(f, list) or not f:
            return None
        return sorted({i for i in f if isinstance(i, int) and not isinstance(i, bool) and i >= 0})

    def _minutes(self, key: str, default: int, lo: int) -> int:
        v = self.bt.get(key)
        return v if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= 1440 else default

    def _endpoints(self, info) -> list[str]:
        eps = list(self.magnet.trackers) + list(self.magnet.web_seeds) + list(self.magnet.peers)
        if info is not None:
            eps += list(info.trackers) + list(info.web_seeds)
        if self.ti is not None:             # (libtorrent's own reading: an announce behind a broken list, httpseeds)
            eps += [str(a.url) for a in self.ti.trackers()] + [str(w.get("url", "")) for w in self.ti.web_seeds()]
        eps += [str(p) for p in self.bt.get("peers") or () if isinstance(p, str)]
        return eps

    def _lt_info(self, data: bytes):
        """libtorrent's ``torrent_info`` of the .torrent ``data``; a PermanentError when libtorrent refuses what
        torrent_meta read (its own checks: piece hashes, piece size ...)."""
        lt = bt_session.libtorrent()
        try:
            return lt.torrent_info(lt.bdecode(data))
        except Exception as e:  # noqa: BLE001 - the binding raises RuntimeError / TypeError
            self.em.log(f"libtorrent 无法读取种子文件：{type(e).__name__}: {e}", "debug")
            raise PermanentError(UNREADABLE) from e

    # ------------------------------------------------------------ the layout
    def prepare(self, info) -> None:
        """Take the torrent's metadata: the safe layout (a refusal ends the task), the files to download."""
        if info.ident != self.ident and not (info.btmh and "m" + info.btmh[4:] == self.ident):
            raise PermanentError(WRONG_TORRENT)
        self.info = info
        self.name = _shown(info.name) or self.name
        lay = TM.safe_layout(info, self.root, self.incomplete)
        if lay.problem:
            # (v0.14 review ux_docs-8: a torrent with no data at its root takes the BT root as set at its next start)
            raise PermanentError(lay.problem + ("，然后右键「重试」" if lay.problem.startswith(TOO_LONG_HEAD) else ""))
        self.layout = lay
        for n in lay.notes:
            self.em.log(n, "debug")
        if lay.notes:
            self.em.log(f"为了在 Windows 上安全保存，调整了种子里的文件名（{len(lay.notes)} 处，见日志）")
        pick = set(self.selection) if self.selection is not None else None
        self.wanted = [i for i, p in enumerate(lay.paths) if p is not None and (pick is None or i in pick)]
        if not self.wanted:
            self.wanted = [i for i, p in enumerate(lay.paths) if p is not None]
        if not self.wanted:
            raise PermanentError(NOTHING)
        self.fetch = list(self.wanted)

    def wanted_bytes(self, indices=None) -> int:
        if self.info is None:
            return 0
        return sum(self.info.files[i].size for i in (self.wanted if indices is None else indices))

    def _rels(self, indices) -> list[str]:
        return [self.layout.paths[i] for i in indices]

    def _final_of(self, i: int) -> str:
        parts = Path(self.layout.paths[i]).parts
        return os.path.join(self.root, self.final_top, *parts[1:])

    # ------------------------------------------------------------ the run
    def run(self) -> None:
        from ..core.bt_policy import require_bt_available

        require_bt_available()
        if is_dry_run(self.spec):
            return self.dry_run()
        data = bt_storage.load_torrent_file(self.ident, str(self.bt.get("torrent") or ""))
        info = None
        if data:
            try:
                info = TM.read_torrent(data)
            except TM.TorrentError as e:
                raise PermanentError(str(e)) from e
            self.prepare(info)
        self.pin()
        if info is not None and bt_storage.plain_final(self.state.get("final")) and self.finished_before():
            return
        if data:
            self.ti = self._lt_info(data)           # (refused before anything is made below the BT root)
        left = self.wanted_bytes(self.fetch) - (self._done_saved() if self.fetch == self.wanted else 0)
        refusal = bt_storage.reserve_refusal(self.root, self.reserve, left)
        if refusal:
            from ..core.errors import DiskFullError

            raise DiskFullError(refusal)
        service = bt_storage.sync_folder(self.root)
        if service:
            text = SYNC_WARN_ANY if service == bt_storage.SYNC_ANY else SYNC_WARN
            self.em.warn(text.format(service=service, path=self.root))
        try:
            os.makedirs(self.incomplete, exist_ok=True)
        except OSError as e:
            raise bt_storage.file_error(getattr(e, "winerror", None) or e.errno or 0,
                                        "system" if getattr(e, "winerror", None) else "generic",
                                        self.incomplete, self.root, "mkdir") from e
        awake = bool(self.bt.get("keep_awake", True)) and keep_awake(True)
        try:
            self.session = bt_session.open_session(self.opts, endpoints=self._endpoints(info))
            self.add(data)
            self.loop()
            self.complete()
        finally:
            self.teardown()
            if awake:
                keep_awake(False)

    def _done_saved(self) -> int:
        d = self.state.get("done")
        return d if isinstance(d, int) and d > 0 else 0

    def pin(self) -> None:
        """The first start pins the root and the .incomplete folder (and the selection) in the state file.  v0.14
        review known (a): a torrent the scheduler gave another root (``settings.refresh_bt_spec``: nothing of it was
        left at the pinned one, ``TM.keeps_root``) is pinned there anew - the old place's finished name, progress and
        resume data are not its any more."""
        old = str(self.state.get("root") or "")
        if old and os.path.normcase(os.path.abspath(old)) == os.path.normcase(self.root):
            return
        fields = {"root": self.root, "incomplete": self.incomplete, "name": self.name}
        if old:
            # Invalidate before saving the new pin: a crash before the next resume save must not leave A's
            # verified-piece map attached to B's newly allocated sparse files on the following start.
            bt_storage.drop_resume(self.ident)
            fields.update(final="", done=0)
            self.repinned = True
            self.em.log(f"这个种子原来的保存位置（{old}）里已经没有它的数据：改存到 {self.root}")
        if "files" in self.bt:
            fields["files"] = self.selection
        self.state = TM.save_state(self.ident, **fields)

    def finished_before(self) -> bool:
        """A torrent that finished in an earlier attempt (state ``final``): when every chosen file is in its final
        place they are reported (「已存在」) - no session.  Otherwise only the others are fetched: libtorrent checks
        what is still in the .incomplete folder (a move cut short by a crash is finished there at once; a sparse
        file's length says nothing about its data) and the move goes on into the same folder (False)."""
        # (v0.14 review bt-2: a value that is no plain name below the root - a hand-edited state - counts as none: the
        # move picks a fresh name inside the root and writes it over)
        self.final_top = bt_storage.plain_final(self.state.get("final"))
        if not self.final_top or not self.layout:
            return False
        there = {i for i in self.wanted
                 if os.path.isfile(self._final_of(i)) and os.path.getsize(self._final_of(i)) == self.info.files[i].size}
        if len(there) == len(self.wanted):
            self._move_and_report(self.wanted)
            return True
        self.fetch = [i for i in self.wanted if i not in there]
        if not any(os.path.lexists(os.path.join(self.incomplete, self.layout.paths[i])) for i in self.fetch):
            self.em.log(f"这个种子下载完成过，缺了 {len(self.fetch)} 个文件：只下载这些文件")
        return False

    # ------------------------------------------------------------ the session
    def add(self, data: bytes) -> None:
        lt = self.session.lt
        atp = None
        # A resume belongs to its own incomplete folder.  Check even after pin(): an earlier build could have
        # saved a new root and crashed with the old resume still on disk (or its removal may have failed).
        resume = None if self.repinned else bt_storage.load_resume(self.ident)
        if resume:
            try:
                atp = lt.read_resume_data(resume)
                if _ident_of_hashes(atp.info_hashes) not in (self.ident, ""):
                    atp = None
                elif not atp.save_path or os.path.normcase(os.path.abspath(atp.save_path)) != \
                        os.path.normcase(self.incomplete):
                    self.em.log("续传数据的保存位置已改变，重新检查已下载的部分", "debug")
                    bt_storage.drop_resume(self.ident)
                    atp = None
            except Exception as e:  # noqa: BLE001 - a broken resume file: start from the data on disk
                self.em.log(f"续传数据无法读取，重新检查已下载的部分（{type(e).__name__}）", "debug")
                atp = None
        if atp is None:
            # torrent_meta's reading of the link, not libtorrent's: the hash the task is named by, and only the
            # trackers / web seeds / peers the loopback rule saw (libtorrent refuses some links the router takes, e.g.
            # text glued to the hash, and takes a few keys of its own)
            atp = lt.parse_magnet_uri(TM.magnet_uri(self.magnet))
            atp.file_priorities = []
            atp.peers = _peers(self.magnet.peers)
        ti = None
        if data:
            ti = self.ti if self.ti is not None else self._lt_info(data)
            atp.ti = ti
            if self.info is not None and self.info.private and self.info.trackers:
                # (a private torrent: only its own trackers, its .torrent's; a magnet's metadata names none - then
                # the magnet's are its own and stay)
                atp.trackers = []
        atp.save_path = self.incomplete
        atp.storage_mode = lt.storage_mode_t.storage_mode_sparse
        flags = int(atp.flags) & ~int(lt.torrent_flags.auto_managed) & ~int(lt.torrent_flags.paused) \
            & ~int(lt.torrent_flags.upload_mode) & ~int(lt.torrent_flags.seed_mode)
        self.metadata_upload_mode = ti is None and self.selection is not None
        if self.metadata_upload_mode:
            # Metadata still transfers in upload_mode, but native piece requests cannot race on_metadata's
            # selection/layout work (v2's file indices are unknown until then). auto_managed stays off.
            flags |= int(lt.torrent_flags.upload_mode)
        if ti is None and self.selection is not None and self.magnet.btih:
            # a v1 / hybrid magnet with a known choice: libtorrent applies it the moment the metadata arrives (our
            # indices are libtorrent's there; the safe names follow at once, on_metadata)
            pick = set(self.selection)
            atp.file_priorities = [PRIORITY if i in pick else 0 for i in range(bt_safety.MAX_FILES)]
        for key, flag in (("pex", lt.torrent_flags.disable_pex), ("dht", lt.torrent_flags.disable_dht),
                          ("lsd", lt.torrent_flags.disable_lsd)):
            # A fastresume keeps these bits; a currently enabled discovery method must clear its old disable bit.
            flags &= ~int(flag)
            if not self.opts[key]:
                flags |= int(flag)
        atp.flags = flags
        if ti is not None:
            self._layout_params(atp, ti)
        if ti is None:
            self.session.peer_log(True)         # (until the metadata is there: a too big one is told only there)
        self.discovery_peers = len(set(tuple(peer) for peer in atp.peers) | set(_peers(self.bt.get("peers"))))
        self.handle = self.session.add_torrent(atp)
        for ep in _peers(self.bt.get("peers")):
            self.handle.connect_peer(ep)
        if ti is None:
            self.em.log(f"{META_WAIT}（{self.name}）")

    def _layout_params(self, atp, ti) -> None:
        self.map = lt_index_map(self.info, ti) or {}
        if not self.map:
            raise PermanentError("种子文件的文件列表无法读取，未下载任何内容")
        prios, renamed = self._priorities(ti)
        atp.file_priorities = prios
        atp.renamed_files = renamed

    def _priorities(self, ti) -> tuple[list, dict]:
        fs = ti.files()
        prios = [0] * fs.num_files()
        renamed = {}
        want = set(self.fetch)
        for i, j in self.map.items():
            p = self.layout.paths[i]
            if p is None:
                continue
            if i in want:
                prios[j] = PRIORITY
            if fs.file_path(j) != p:
                renamed[j] = p
        return prios, renamed

    def on_metadata(self) -> None:
        """A magnet's metadata arrived (handled at once: the loop sleeps in libtorrent's wait for alerts): kept as a
        .torrent, the safe layout and the chosen files applied. Selected magnets stay in upload_mode until this
        completes: metadata can transfer, but no payload is requested before the safe file priorities are in place.
        Once only: the status loop calls it as well when its alert never came (a full alert queue drops alerts)."""
        if self.info is not None and self.map:
            return
        self.session.peer_log(False)
        ti = self.handle.torrent_file()
        try:
            is_private = bool(ti.priv())
        except Exception:  # noqa: BLE001
            is_private = False
        if is_private:
            stripped = self.session.strip_injected_trackers(
                self.handle, ti, own_trackers=self.magnet.trackers
            )
            if stripped:
                self.em.log(f"私有种子：已移除 {stripped} 个公共 tracker", "debug")
        data = bt_storage.store_metadata(self.ident, ti.info_section())
        try:
            self.prepare(TM.read_torrent(data))
        except TM.TorrentError as e:
            raise PermanentError(str(e)) from e
        self.map = lt_index_map(self.info, ti) or {}
        if not self.map:
            raise PermanentError("种子信息里的文件列表无法读取，未下载任何内容")
        prios, renamed = self._priorities(ti)
        for j, p in renamed.items():
            self.handle.rename_file(j, p)
        self.handle.prioritize_files(prios)
        self.handle.get_file_priorities()      # (a synchronous call: the new priorities are in place after it)
        TM.save_state(self.ident, name=self.name, total=self.wanted_bytes())
        self.em.log(f"已取到种子信息：{self.name} · {len(self.wanted)} 个文件 · {size_text(self.wanted_bytes())}")
        self._room(self.wanted_bytes())
        if self.metadata_upload_mode:
            self.handle.unset_flags(self.session.lt.torrent_flags.upload_mode)
            self.metadata_upload_mode = False

    def _room(self, remaining: int) -> None:
        refusal = bt_storage.reserve_refusal(self.root, self.reserve, remaining)
        if refusal:
            from ..core.errors import DiskFullError

            raise DiskFullError(refusal)

    def on_alert(self, a) -> None:
        """One alert (dispatched by its class name; the message text of an error alert is never used: Windows' system
        messages come in the ANSI code page)."""
        kind = type(a).__name__
        if kind == "metadata_received_alert":
            self.on_metadata()
        elif kind == "peer_log_alert":
            self._peer_log(a)
        elif kind in ("file_error_alert", "torrent_error_alert"):
            err = getattr(a, "error", None)
            try:
                value, category = int(err.value()), str(err.category().name())
            except Exception:  # noqa: BLE001 - no error code: nothing to map
                return
            if not value:
                return
            name = getattr(a, "filename", "")
            try:
                name = name() if callable(name) else name
            except Exception:  # noqa: BLE001
                name = ""
            op = ""
            try:
                op = str(self.session.lt.operation_name(a.op)) if hasattr(a, "op") else ""
            except Exception:  # noqa: BLE001
                op = ""
            raise bt_storage.file_error(value, category, str(name or ""), self.root, op)
        elif kind == "save_resume_data_alert":
            self._write_resume(a)
        elif kind == "fastresume_rejected_alert":
            self.em.log("续传数据和磁盘上的文件对不上：重新检查已下载的部分", "warn")
        elif kind == "hash_failed_alert":
            self.em.log(f"分块 {a.piece_index} 校验失败，重新下载", "debug")
        elif kind == "file_rename_failed_alert":
            raise TransientError("BT 文件改名失败（为了安全保存而调整的文件名），稍后自动再试")

    def _peer_log(self, a) -> None:
        """A peer log line while a magnet waits for its metadata: a peer whose metadata is larger than libtorrent takes
        (``bt_session.MAX_METADATA``; libtorrent says so nowhere else).  Told once; the loop stops waiting
        ``META_BIG_WAIT`` seconds later (another peer may still give it, the hash decides)."""
        if self.info is not None:
            return
        try:
            m = _TOO_BIG_RE.search(str(a.log_message()))
        except Exception:  # noqa: BLE001 - a line the binding cannot decode
            return
        if not m:
            return
        size = int(m.group(1))
        if not self.big_meta:
            self.big_meta_at = time.monotonic()
            self.em.log(META_BIG_SEEN.format(size=size_text(size), wait=int(META_BIG_WAIT)), "warn")
        self.big_meta = max(self.big_meta, size)

    def _write_resume(self, a) -> None:
        try:
            bt_storage.save_resume(self.ident, self.session.lt.write_resume_data_buf(a.params))
        except Exception as e:  # noqa: BLE001 - the next save tries again
            self.em.log(f"续传数据保存失败：{type(e).__name__}: {e}", "debug")

    def save_resume(self, flush: bool) -> bool:
        """Ask libtorrent for the resume data now and write it (blocks of unfinished pieces included); True when it
        came within ``RESUME_WAIT`` seconds."""
        h, lt = self.handle, self.session.lt
        if h is None or not h.is_valid():
            return False
        try:
            h.save_resume_data(int(lt.save_resume_flags_t.flush_disk_cache) if flush else 0)
        except Exception:  # noqa: BLE001
            return False
        deadline = time.monotonic() + RESUME_WAIT
        while time.monotonic() < deadline:
            self.session.wait(100)
            for a in self.session.alerts():             # (audited like every other alert)
                if isinstance(a, lt.save_resume_data_alert):
                    self._write_resume(a)
                    return True
                if isinstance(a, lt.save_resume_data_failed_alert):
                    return False
        return False

    def _save_state(self, st) -> None:
        try:
            TM.save_state(self.ident, name=self.name, total=int(st.total_wanted), done=int(st.total_wanted_done),
                          uploaded=int(st.all_time_upload))
        except OSError:
            pass

    def _close(self) -> None:
        session, self.session = self.session, None
        if session.perf:
            self.em.log("BT 性能提示次数：" + ", ".join(f"{k} {v}" for k, v in sorted(session.perf.items())), "debug")
        session.close()

    def teardown(self) -> None:
        """The session goes, the resume data first (also after an error), inside ``run``."""
        if self.session is None:
            return
        try:
            if self.handle is not None and self.handle.is_valid():
                # paused first: nothing arrives after the resume data is taken, so everything written is in it (only
                # requests still in flight are lost: at most a piece is fetched again)
                self.handle.pause()
                if self.save_resume(flush=True):
                    self._save_state(self.handle.status())
        except Exception:  # noqa: BLE001 - leaving is what matters now
            pass
        self.handle = None
        self._close()

    # ------------------------------------------------------------ the loop
    def _state(self, st, now: float, since_peer: float, since_progress: float) -> str:
        S = self.session.lt.torrent_status.states
        if not st.has_metadata or st.state == S.downloading_metadata:
            return "metadata"
        if st.state in (S.checking_files, S.checking_resume_data, S.queued_for_checking, S.allocating):
            return "checking"
        if st.is_finished or st.state in (S.finished, S.seeding):
            return "finished"
        if now - since_peer >= NO_PEERS or (now - since_progress >= NO_PROGRESS and not st.download_payload_rate):
            return "stalled"
        return "downloading"

    def _metadata_diagnostic(self, st, now: float, elapsed: float) -> None:
        """Explain discovery separately from payload speed, with bounded logs and no peer/tracker URLs."""
        since = now - self.last_metadata_diag
        if now - self.last_metadata_probe < META_DIAG_CHANGE:
            return
        self.last_metadata_probe = now
        evidence = self.session.discovery_status()
        trackers = None
        try:
            trackers = len(self.handle.trackers())
        except Exception:  # noqa: BLE001 - unknown must not be presented as no source
            pass
        peers = max(0, int(st.num_peers))
        snapshot = (evidence, trackers, peers, elapsed >= META_DIAG_EVERY)
        if snapshot == self.last_metadata_snapshot and since < META_DIAG_EVERY:
            return
        self.last_metadata_diag, self.last_metadata_snapshot = now, snapshot

        def shown(value):
            return "未知" if value is None else str(value)

        def switch(value):
            return "开" if value else "关"

        running = {True: "运行", False: "未运行", None: "未知"}[evidence["dht_running"]]
        listening = {True: "就绪", False: "未就绪", None: "未知"}[evidence["listening"]]
        paused = {True: "暂停", False: "运行", None: "未知"}[evidence["paused"]]
        errors = []
        for key, label in (("listen", "监听失败"), ("tracker", "tracker错误"),
                           ("tracker_warning", "tracker警告"), ("udp", "UDP错误")):
            event = evidence["errors"].get(key)
            if event:
                details = [f"{label}{event['count']}次"]
                if "code" in event:
                    details.append(f"错误码{event['code']}")
                if "http" in event:
                    details.append(f"HTTP {event['http']}")
                errors.append("/".join(details))
        text = (f"BT 种子信息诊断：DHT{switch(self.opts['dht'])}（{running}），PEX{switch(self.opts['pex'])}，"
                f"本地发现{switch(self.opts['lsd'])}；tracker {shown(trackers)}，直连来源{self.discovery_peers}；"
                f"DHT节点{shown(evidence['dht_nodes'])}，引导配置{shown(evidence['bootstrap_nodes'])}；"
                f"已连节点{peers}，监听{listening}（端口{shown(evidence['listen_port'])}），会话{paused}")
        if errors:
            text += "；" + "，".join(errors)
        if evidence["paused"] is True:
            text += "。会话已暂停，可重试任务。"
        elif not peers and trackers == 0 and not self.discovery_peers and not self.opts["dht"]:
            text += "。缺少互联网初始节点来源：启用DHT，或使用来源提供的tracker/种子文件；PEX需要先连接节点。"
        elif not peers and self.opts["dht"] and elapsed >= META_DIAG_EVERY:
            if evidence["dht_nodes"] == 0:
                text += "。尚未加入DHT网络，可能仍在引导或UDP受限；可检查防火墙/UDP，或使用来源提供的tracker/种子文件。"
            elif evidence["dht_nodes"] is not None:
                text += "。DHT已有网络节点，仍未找到提供此种子信息的节点；可尝试来源提供的tracker/种子文件。"
        self.em.log(text)

    def loop(self) -> None:
        """The status loop until every chosen file is there (``finished``); a stop, a timeout, the 保留空间 check or a
        file error raise."""
        em, h = self.em, self.handle
        now = time.monotonic()
        t0 = last_resume = last_room = last_peers = since_peer = since_progress = now
        meta_limit = self._minutes("meta_minutes", 30, 1) * MINUTE
        stall_minutes = self._minutes("stall_minutes", 60, 0)
        last_done = -1
        last_look = 0.0
        while True:
            for a in self.session.alerts():
                self.on_alert(a)
            if em.control.stopped:
                raise StopRequested(em.control.why)
            now = time.monotonic()
            if now - last_look < STATUS_EVERY:
                # the loop's sleep: libtorrent's wait for its next alert (a magnet's metadata is taken at once), the
                # stop flag looked at after every wake (at most STATUS_EVERY later)
                self.session.wait(max(10, int((STATUS_EVERY - (now - last_look)) * 1000)))
                continue
            last_look = now
            st = h.status()
            if st.has_metadata and self.info is None:
                self.on_metadata()              # (its alert was dropped or is still on its way)
            now = time.monotonic()
            if st.num_peers > 0:
                since_peer = now
            elif now - since_peer >= NO_PEERS:
                self.session.flag(bt_session.HINT_NO_PEERS)
            if st.total_wanted_done != last_done:
                last_done, since_progress = st.total_wanted_done, now
            state = self._state(st, now, since_peer, since_progress)
            kept = int(st.total_payload_download) - int(st.total_failed_bytes) - int(st.total_redundant_bytes)
            self.got = max(self.got, kept)
            if state == "finished":
                return                          # (complete() reports 'moving', then 'finished' once it is moved)
            if state != self.last_state:
                self._said(state, st)
            if state == "metadata":
                self._metadata_diagnostic(st, now, now - t0)
            if state == "metadata" and self.big_meta and (now - self.big_meta_at >= META_BIG_WAIT
                                                          or now - t0 >= meta_limit):
                raise PermanentError(META_TOO_BIG.format(size=size_text(self.big_meta)))
            if state == "metadata" and now - t0 >= meta_limit:
                raise PermanentError(META_TIMEOUT.format(n=int(meta_limit // MINUTE)))
            if state in ("checking", "metadata"):
                since_progress = now
            elif stall_minutes and now - since_progress >= stall_minutes * MINUTE:
                text = STALL_NONE if st.num_peers == 0 else STALL_SOME
                raise PermanentError(text.format(n=stall_minutes, peers=st.num_peers))
            if state in ("downloading", "stalled") and now - last_room >= ROOM_EVERY:
                last_room = now
                self._room(int(st.total_wanted) - int(st.total_wanted_done))
            if now - last_peers >= PEERS_EVERY:
                last_peers = now
                self.session.check_peers(h, st)
            if now - last_resume >= RESUME_EVERY and st.has_metadata:
                last_resume = now
                h.save_resume_data(int(self.session.lt.save_resume_flags_t.only_if_modified))
                self._save_state(st)
            self._report(st, state)

    def _said(self, state: str, st) -> None:
        """One log line per new state (the task line shows it)."""
        prev, self.last_state = self.last_state, state
        if state == "checking":
            self.em.log(CHECKING)
        elif state == "downloading" and prev in ("", "metadata", "checking"):
            self.em.log(f"开始下载：{self.name}（{len(self.wanted)} 个文件，{size_text(int(st.total_wanted))}）")
        elif state == "stalled":
            # (v0.14 review ux_docs-5: also with peers connected that have none of the missing data)
            peers = int(st.num_peers)
            self.em.log(WAITING_SOME.format(peers=peers) if peers > 0 else WAITING)
        elif state == "downloading" and prev == "stalled":
            self.em.log("节点恢复，继续下载")

    def _report(self, st, state: str, folder: str = "") -> None:
        from .bandwidth_runtime import active_budget
        budget = active_budget()
        if budget is not None:
            budget.observe_bt(self.handle, self.session.lt, state)
        total = int(st.total_wanted) if st.has_metadata else 0
        done = int(st.total_wanted_done) if st.has_metadata else 0
        if state == "checking" and total > 0 and st.state == self.session.lt.torrent_status.states.checking_files:
            # the check's own progress (「校验 N%」: libtorrent counts the pieces it has looked at), not the share of
            # the data found good so far
            done = min(total, int(total * max(0, int(st.progress_ppm)) / 1_000_000))
        rate = int(st.download_payload_rate)
        eta = (total - done) / rate if rate > 0 and total > done else None
        self.em.transfer(self.name, folder or self.incomplete, state, done, total, self.got, rate,
                         int(st.upload_payload_rate), int(st.all_time_upload), int(st.num_peers), int(st.num_seeds),
                         eta, len(self.wanted) if self.info is not None else 0, self.session.hint())

    # ------------------------------------------------------------ the end
    def complete(self) -> None:
        """Every chosen file is there and verified: the upload stops at once (no seeding), the resume data is saved
        (an interrupted move goes on next time), the session goes, the files move to their final place."""
        h = self.handle
        h.pause()
        self.save_resume(flush=True)
        st = h.status()
        self._save_state(st)
        self.handle = None
        self._close()
        self._move_and_report(self.wanted, uploaded=int(st.all_time_upload))

    def _move_and_report(self, indices: list, uploaded: Optional[int] = None) -> None:
        rels = self._rels(indices)
        top = Path(rels[0]).parts[0]
        single = len(Path(rels[0]).parts) == 1
        if not self.final_top:
            self.final_top = bt_storage.free_name(self.root, top, single)
            TM.save_state(self.ident, final=self.final_top)
        folder = self.root if single else os.path.join(self.root, self.final_top)
        total = self.wanted_bytes()
        up = uploaded if uploaded is not None else int(self.state.get("uploaded") or 0)
        files = len(self.wanted)
        self.em.transfer(self.name, folder, "moving", total, total, self.got, 0, 0, up, 0, 0, None, files)
        self.em.log(f"下载完成，正在移到 {folder}")
        earlier = [not os.path.lexists(os.path.join(self.incomplete, r)) for r in rels]     # (moved by an earlier run)
        try:
            paths = bt_storage.finish_move(self.incomplete, self.root, rels, self.final_top)
        except OSError as e:
            raise TransientError(MOVE_FAILED.format(err=f"{type(e).__name__}: {e}")) from e
        if single and paths and os.path.basename(paths[0]) != self.final_top:
            # (the file's name was taken by another file meanwhile: it went to 「 (2)」, and that is its name now)
            self.final_top = os.path.basename(paths[0])
            TM.save_state(self.ident, final=self.final_top)
        marked = sum(1 for p in paths if bt_safety.mark_zone(p))
        if marked:
            self.em.log(f"已给 {marked} 个可执行文件、脚本、压缩包或 Office 文件加上「来自网络」标记", "debug")
        n_left, disk_left = bt_storage.leftover(self.incomplete)
        if n_left:
            self.em.log(LEFTOVER.format(n=n_left, size=size_text(disk_left)))
        bt_storage.drop_resume(self.ident)
        TM.save_state(self.ident, done=total, total=total, uploaded=up)
        for p, old in zip(paths, earlier, strict=True):
            if old:
                self.em.file("skip", p, "已存在")
            else:
                self.em.file("ok", p, "")
        self.em.transfer(self.name, folder, "finished", total, total, self.got, 0, 0, up, 0, 0, None, files)

    def dry_run(self) -> None:
        """``--dry-run``: a .torrent's files and sizes (nothing written, no swarm); a magnet without its metadata:
        nothing (it never joins a swarm)."""
        data = bt_storage.load_torrent_file(self.ident, str(self.bt.get("torrent") or ""))
        if not data:
            self.em.log("试运行：磁力链接不加入 BT 网络，没有种子信息可以列出（不下载任何内容）")
            return
        try:
            info = TM.read_torrent(data)
        except TM.TorrentError as e:
            raise PermanentError(str(e)) from e
        self.prepare(info)
        self.em.log(f"试运行：{self.name} · {len(self.wanted)} 个文件 · {size_text(self.wanted_bytes())}"
                    "（只列出，不写任何文件，不加入 BT 网络）")
        self.final_top = Path(self.layout.paths[self.wanted[0]]).parts[0] if self.wanted else ""
        for n, i in enumerate(self.wanted):
            path = self._final_of(i)
            if n < LIST_MAX:
                self.em.log(f"  {path}（{size_text(info.files[i].size)}）")
            self.em.file("ok", path, "dry-run", dry_run=True)
        if len(self.wanted) > LIST_MAX:
            self.em.log(f"  ……另外 {len(self.wanted) - LIST_MAX} 个文件")


class BtEngine(Engine):
    name = "bt"

    def run(self, spec: TaskSpec, em: Emitter) -> None:
        from ..core.bt_policy import require_bt_available

        require_bt_available()
        _Run(spec, em).run()


# ====================================================================== the selftest
def bt_selftest(tmp, size: int = SELFTEST_SIZE) -> dict:
    """One transfer of ``size`` bytes between two loopback sessions in the folder ``tmp`` (removed afterwards):
    ``{"ok", "version", "bytes", "seconds", "note"}`` - ``bytes`` the payload received, ``note`` '' or why it
    failed.  Never raises; never touches any network (both sessions are 127.0.0.1 only)."""
    from ..core.bt_policy import require_bt_available

    require_bt_available()
    t0 = time.monotonic()
    out = {"ok": False, "version": "", "bytes": 0, "seconds": 0.0, "note": ""}
    work = Path(str(tmp)) / f"og-bt-selftest-{os.getpid()}"
    sessions: list = []
    try:
        lt = bt_session.libtorrent()
        out["version"] = str(getattr(lt, "__version__", ""))
        size = max(1, int(size))
        src = work / "seed" / "selftest.bin"
        src.parent.mkdir(parents=True, exist_ok=True)
        want = hashlib.sha256()
        with open(src, "wb") as f:
            left = size
            while left > 0:
                block = os.urandom(min(left, MB))
                want.update(block)
                f.write(block)
                left -= len(block)
        fs = lt.file_storage()
        lt.add_files(fs, str(src))
        ct = lt.create_torrent(fs, MB)
        lt.set_piece_hashes(ct, str(src.parent))
        data = lt.bencode(ct.generate())
        quiet = {"dht": False, "lsd": False, "upnp": False, "pex": False, "up_kb": 0, "down_kb": 0}
        deadline = time.monotonic() + 60    # native startup and transfer share the original single budget
        seeder = bt_session.open_session(quiet, loopback=True)
        sessions.append(seeder)
        leecher = bt_session.open_session(quiet, loopback=True)
        sessions.append(leecher)
        pa = lt.add_torrent_params()
        pa.ti = lt.torrent_info(lt.bdecode(data))
        pa.save_path = str(src.parent)
        pa.flags = (int(pa.flags) | int(lt.torrent_flags.seed_mode)) & ~int(lt.torrent_flags.auto_managed) \
            & ~int(lt.torrent_flags.paused)
        hs = seeder.add_torrent(pa)
        pb = lt.add_torrent_params()
        pb.ti = lt.torrent_info(lt.bdecode(data))
        pb.save_path = str(work / "leech")
        pb.flags = int(pb.flags) & ~int(lt.torrent_flags.auto_managed) & ~int(lt.torrent_flags.paused)
        hb = leecher.add_torrent(pb)

        def check_alerts():
            for session in sessions:
                for alert in session.alerts():
                    kind = type(alert).__name__
                    if kind in ("listen_failed_alert", "torrent_error_alert", "file_error_alert"):
                        try:
                            code = int(alert.error.value())
                        except Exception:  # noqa: BLE001 - do not use native messages or path-bearing error text
                            code = "未知"
                        raise RuntimeError(f"BT 自检原生错误：{kind}（错误码{code}）")

        # Both session listeners and torrent startup are asynchronous. A one-shot connect to port 0 never recovers.
        while True:
            check_alerts()
            port = int(seeder.ses.listen_port())
            ready = bool(hs.status().is_seeding)
            if time.monotonic() >= deadline:
                raise RuntimeError(f"60 秒内 BT 自检未就绪（监听端口{port}，种子就绪{ready}）")
            if port > 0 and seeder.ses.is_listening() and ready:
                break
            seeder.wait(50)
        hb.connect_peer((bt_session.LOOPBACK_HOST, port))
        st = hb.status()
        while time.monotonic() < deadline and not st.is_finished:
            check_alerts()
            time.sleep(0.05)
            st = hb.status()
        out["bytes"] = int(st.total_payload_download)
        if not st.is_finished:
            out["note"] = f"60 秒内没有传完（{st.total_wanted_done}/{size} 字节）"
        else:
            hb.pause()
            got = hashlib.sha256()
            with open(work / "leech" / "selftest.bin", "rb") as f:
                for block in iter(lambda: f.read(MB), b""):
                    got.update(block)
            out["ok"] = got.digest() == want.digest()
            out["note"] = "" if out["ok"] else "传完的数据和原文件不一致"
    except Exception as e:  # noqa: BLE001 - the probe reports, never raises
        out["note"] = f"{type(e).__name__}: {e}"[:500]
    finally:
        for s in sessions:
            s.close()
        shutil.rmtree(work, ignore_errors=True)
        out["seconds"] = round(time.monotonic() - t0, 3)
    return out
