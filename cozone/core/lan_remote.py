"""Opt-in PIN-protected LAN Phone Remote Web Companion for COZONE Studio (P3-1)."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import mimetypes
import os
from pathlib import Path
import secrets
import socket
import socketserver
import sys
import threading
import time
from typing import Callable
from urllib.parse import parse_qs, unquote, urlsplit

from .. import __version__
from .legacy_names import LEGACY_PIN_HEADER
from .platform_groups import ALL_NETDISK_SET

DEFAULT_LAN_PORT = 19766
MAX_LAN_BODY = 64 * 1024

REMOTE_ACTIONS: tuple[str, ...] = (
    "live_next",
    "live_prev",
    "live_play_key",
    "cinema_search",
    "music_toggle",
    "volume",
    "fullscreen",
    "sleep_timer",
)
REMOTE_ACTION_SET: frozenset[str] = frozenset(REMOTE_ACTIONS)

# PIN brute-force guard: 5 failures lock 30s; each further failure doubles up to 10 minutes.
PIN_MAX_FAILURES = 5
PIN_LOCK_BASE_SEC = 30.0
PIN_LOCK_MAX_SEC = 600.0
PIN_MAX_TRACKED_CLIENTS = 256

_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data:; base-uri 'none'; form-action 'none'; "
    "frame-ancestors 'none'"
)

_CLIENT_DISCONNECT_ERRORS = (
    BrokenPipeError,
    ConnectionResetError,
    ConnectionAbortedError,
)


class _LanHTTPServer(ThreadingHTTPServer):
    """Threading HTTP server without Windows getfqdn() DNS stall or client-disconnect tracebacks."""

    daemon_threads = True
    block_on_close = False

    def server_bind(self) -> None:
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host or "127.0.0.1")
        self.server_port = int(port)

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, _CLIENT_DISCONNECT_ERRORS):
            return
        super().handle_error(request, client_address)


class PinAttemptLimiter:
    """Per-client-IP PIN failure budget with exponential lockout (thread-safe)."""

    def __init__(self, *, now: Callable[[], float] | None = None):
        self._now = now or time.monotonic
        self._lock = threading.Lock()
        self._state: dict[str, tuple[int, int, float]] = {}

    def retry_after(self, client: str) -> float:
        now = self._now()
        with self._lock:
            _failures, _locks, locked_until = self._state.get(client, (0, 0, 0.0))
        return max(0.0, locked_until - now)

    def record_failure(self, client: str) -> float:
        """Count one rejected PIN and return seconds the client must wait (0 when not locked)."""
        now = self._now()
        with self._lock:
            failures, locks, locked_until = self._state.get(client, (0, 0, 0.0))
            if locked_until > now:
                return locked_until - now
            failures += 1
            if failures >= PIN_MAX_FAILURES or locks > 0:
                locks += 1
                duration = min(PIN_LOCK_MAX_SEC, PIN_LOCK_BASE_SEC * (2 ** (locks - 1)))
                locked_until = now + duration
                failures = 0
            self._prune(now)
            self._state[client] = (failures, locks, locked_until)
            return max(0.0, locked_until - now)

    def record_success(self, client: str) -> None:
        with self._lock:
            self._state.pop(client, None)

    def _prune(self, now: float) -> None:
        if len(self._state) < PIN_MAX_TRACKED_CLIENTS:
            return
        for ip in [ip for ip, (_f, _l, until) in self._state.items() if until <= now]:
            self._state.pop(ip, None)
        while len(self._state) >= PIN_MAX_TRACKED_CLIENTS:
            self._state.pop(next(iter(self._state)), None)


def detect_lan_ip() -> str:
    """Best-effort detection of this PC's local Wi-Fi/LAN IPv4 address."""
    try:
        host_ip = socket.gethostbyname(socket.gethostname())
        if host_ip and not host_ip.startswith(("127.", "169.254.")):
            return host_ip
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127."):
                return ip
    except OSError:
        pass
    return "127.0.0.1"


_MOBILE_HTML = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1">
<title>手机遥控</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing:border-box; }
  body { margin:0; padding:14px 14px 48px; font-family:system-ui,-apple-system,"Microsoft YaHei",sans-serif; background:#0b0f19; color:#e5e7eb; }
  h1 { font-size:18px; margin:0 0 12px; display:flex; justify-content:space-between; align-items:center; letter-spacing:0.2px; }
  .pill-ver { font-size:11px; padding:3px 8px; border-radius:999px; background:#1e293b; color:#94a3b8; }
  .tabs { display:flex; gap:8px; margin-bottom:14px; background:#121826; padding:5px; border-radius:12px; border:1px solid #243047; }
  .tab-btn { flex:1; border:0; border-radius:9px; padding:10px 8px; font-size:14px; font-weight:600; background:transparent; color:#94a3b8; cursor:pointer; }
  .tab-btn.active { background:#2563eb; color:#fff; box-shadow:0 2px 10px rgba(37,99,235,0.35); }
  .panel { display:none; }
  .panel.active { display:block; }
  .card { background:#141b2b; border:1px solid #253149; border-radius:14px; padding:14px; margin-bottom:12px; }
  .card-title { font-weight:600; font-size:14px; margin-bottom:10px; display:flex; justify-content:space-between; align-items:center; color:#f1f5f9; }
  input, textarea, select { width:100%; background:#0b0f19; color:#f1f5f9; border:1px solid #334155; border-radius:9px; padding:10px; font-size:14px; }
  textarea { min-height:76px; resize:vertical; }
  .row { display:flex; gap:8px; margin-top:8px; align-items:center; }
  .grid2 { display:grid; grid-template-columns:1fr 1fr; gap:8px; }
  .grid3 { display:grid; grid-template-columns:1fr 1fr 1fr; gap:8px; }
  .grid5 { display:grid; grid-template-columns:repeat(5,1fr); gap:6px; }
  button { flex:1; border:0; border-radius:10px; padding:11px 12px; font-size:14px; font-weight:600; background:#2563eb; color:#fff; cursor:pointer; }
  button:active { opacity:0.82; transform:scale(0.98); }
  button.sec { background:#1e293b; color:#e2e8f0; border:1px solid #334155; }
  button.accent { background:#0ea5e9; color:#082f49; }
  button.sm { padding:8px 6px; font-size:12px; border-radius:8px; }
  .remote-hero { background:linear-gradient(135deg,#172554,#1e1b4b); border-color:#3b82f6; }
  .now-title { font-size:16px; font-weight:700; color:#f8fafc; margin-bottom:4px; word-break:break-word; }
  .now-sub { font-size:12px; color:#93c5fd; }
  .vol-row { display:flex; align-items:center; gap:10px; margin-top:8px; }
  input[type=range] { padding:0; border:0; background:transparent; accent-color:#3b82f6; }
  .hit { padding:10px 0; border-bottom:1px solid #242d40; }
  .hit:last-child { border-bottom:0; }
  .tag { display:inline-block; font-size:11px; padding:2px 6px; border-radius:6px; background:#1e3a5f; color:#93c5fd; margin-right:6px; }
  .tag.free { background:#143b29; color:#4ade80; }
  .muted { color:#94a3b8; font-size:12px; }
  #toast { position:fixed; bottom:16px; left:16px; right:16px; background:#1d4ed8; color:#fff; padding:10px 14px; border-radius:10px; display:none; text-align:center; z-index:99; box-shadow:0 6px 20px rgba(0,0,0,0.45); }
</style>
</head>
<body>
  <h1><span>手机遥控</span><span class="pill-ver" id="ver">v__VER__</span></h1>
  <div class="card" style="padding:10px 12px">
    <div class="row" style="margin-top:0">
      <span class="muted" style="white-space:nowrap">访问 PIN</span>
      <input id="pin" aria-label="6 位访问 PIN" style="padding:7px 10px">
    </div>
  </div>
  <div class="tabs">
    <button id="tabBtnRemote" class="tab-btn active" onclick="switchTab('remote')">手机无线遥控器</button>
    <button id="tabBtnFeed" class="tab-btn" onclick="switchTab('feed')">发送链接</button>
  </div>

  <div id="panelRemote" class="panel active">
    <div class="card remote-hero">
      <div class="now-title" id="remoteNow">连接电脑遥控状态中…</div>
      <div class="now-sub" id="remoteMeta">支持直播换台 · 音乐播放 · 音量 · 全屏 · 定时休眠</div>
    </div>
    <div class="card">
      <div class="card-title"><span>直播换台 &amp; 播放控制</span><span class="muted" id="remoteModeBadge">遥控就绪</span></div>
      <div class="grid2">
        <button class="sec" onclick="sendRemote('live_prev')">▲ 上一台</button>
        <button class="sec" onclick="sendRemote('live_next')">▼ 下一台</button>
      </div>
      <div class="grid2" style="margin-top:8px">
        <button onclick="sendRemote('music_toggle')">⏯ 播放 / 暂停</button>
        <button class="accent" onclick="sendRemote('fullscreen')">⛶ 切换全屏</button>
      </div>
      <div class="row" style="margin-top:10px">
        <input id="liveKey" aria-label="频道标识" placeholder="如 cctv1">
        <button class="sec" style="flex:0 0 88px" onclick="playLiveKey()">直达频道</button>
      </div>
    </div>
    <div class="card">
      <div class="card-title"><span>音量调节</span><span class="muted" id="volLabel">80%</span></div>
      <div class="vol-row">
        <button class="sec sm" style="flex:0 0 56px" onclick="stepVolume(-10)">－</button>
        <input id="volSlider" type="range" min="0" max="100" value="80" oninput="onVolInput(this.value)" onchange="setVolume(this.value)">
        <button class="sec sm" style="flex:0 0 56px" onclick="stepVolume(10)">＋</button>
      </div>
    </div>
    <div class="card">
      <div class="card-title"><span>搜索影视</span><span class="muted">推送到电脑影院</span></div>
      <div class="row" style="margin-top:0">
        <input id="cinemaKw" aria-label="搜索影视">
        <button style="flex:0 0 84px" onclick="sendCinemaSearch()">搜索</button>
      </div>
    </div>
    <div class="card">
      <div class="card-title"><span>定时休眠</span><span class="muted" id="sleepLabel">未开启</span></div>
      <div class="grid5">
        <button class="sec sm" onclick="setSleepTimer(0)">关闭</button>
        <button class="sec sm" onclick="setSleepTimer(15)">15分</button>
        <button class="sec sm" onclick="setSleepTimer(30)">30分</button>
        <button class="sec sm" onclick="setSleepTimer(60)">60分</button>
        <button class="sec sm" onclick="setSleepTimer(90)">90分</button>
      </div>
    </div>
  </div>

  <div id="panelFeed" class="panel">
    <div class="card">
      <div class="card-title"><span>粘贴链接或网盘口令</span></div>
      <textarea id="admitText" aria-label="粘贴链接或网盘口令"></textarea>
      <div class="row">
        <button onclick="sendAdmit()">立即让电脑下载</button>
        <button class="sec" onclick="togglePause()">暂停 / 继续队列</button>
      </div>
    </div>
    <div class="card">
      <div class="card-title"><span>搜索网盘</span></div>
      <div class="row" style="margin-top:0">
        <input id="kw" aria-label="搜索网盘">
        <button style="flex:0 0 84px" onclick="doSearch()">搜索</button>
      </div>
      <div id="searchStatus" class="muted" style="margin-top:8px"></div>
      <div id="results"></div>
    </div>
    <div class="card">
      <div class="card-title"><span>电脑实时传输状态与任务控制</span></div>
      <div id="pcStatus" class="muted">加载中…</div>
      <div id="taskList" style="margin-top:10px"></div>
    </div>
  </div>

  <div id="toast"></div>
<script>
const qs = new URLSearchParams(location.search);
if (qs.get('pin')) document.getElementById('pin').value = qs.get('pin');
function switchTab(tab) {
  const isRemote = tab === 'remote';
  document.getElementById('tabBtnRemote').classList.toggle('active', isRemote);
  document.getElementById('tabBtnFeed').classList.toggle('active', !isRemote);
  document.getElementById('panelRemote').classList.toggle('active', isRemote);
  document.getElementById('panelFeed').classList.toggle('active', !isRemote);
}
function toast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg; el.style.display = 'block';
  setTimeout(() => el.style.display = 'none', 2600);
}
function hdrs() { return {'Content-Type':'application/json', 'X-COZONE-Pin': document.getElementById('pin').value.trim()}; }
async function sendRemote(action, payload) {
  try {
    const body = Object.assign({action}, payload || {});
    const r = await fetch('/api/remote/action', {method:'POST', headers:hdrs(), body:JSON.stringify(body)});
    const j = await r.json();
    toast(j.ok ? (j.message || ('已执行: ' + action)) : ('遥控失败: ' + (j.error || r.status)));
    refreshRemoteState();
  } catch { toast('无法连接电脑'); }
}
function playLiveKey() {
  const key = document.getElementById('liveKey').value.trim();
  if (!key) return toast('请输入频道 Key');
  sendRemote('live_play_key', {key});
}
function onVolInput(val) {
  document.getElementById('volLabel').textContent = String(val) + '%';
}
function setVolume(val) {
  const v = Math.max(0, Math.min(100, parseInt(val, 10) || 0));
  document.getElementById('volSlider').value = String(v);
  document.getElementById('volLabel').textContent = String(v) + '%';
  sendRemote('volume', {value: v});
}
function stepVolume(delta) {
  const cur = parseInt(document.getElementById('volSlider').value, 10) || 0;
  setVolume(cur + delta);
}
function sendCinemaSearch() {
  const keyword = document.getElementById('cinemaKw').value.trim();
  if (!keyword) return toast('请输入搜索关键词');
  sendRemote('cinema_search', {keyword});
}
function setSleepTimer(minutes) {
  document.getElementById('sleepLabel').textContent = minutes > 0 ? (String(minutes) + ' 分钟后休眠') : '未开启';
  sendRemote('sleep_timer', {minutes});
}
async function refreshRemoteState() {
  try {
    const r = await fetch('/api/remote/state', {headers: hdrs()});
    const j = await r.json();
    if (!j.ok) {
      document.getElementById('remoteNow').textContent = '请输入正确的 6 位 PIN 连接遥控器';
      return;
    }
    const st = j.state || j;
    const title = String(st.now_playing || st.channel_name || st.title || '电脑端待机中');
    document.getElementById('remoteNow').textContent = title;
    const mode = String(st.mode || st.active_page || '遥控就绪');
    document.getElementById('remoteModeBadge').textContent = mode;
    const metaParts = [];
    if (st.channel_key) metaParts.push('频道: ' + String(st.channel_key));
    if (typeof st.volume === 'number') {
      document.getElementById('volSlider').value = String(st.volume);
      document.getElementById('volLabel').textContent = String(st.volume) + '%';
      metaParts.push('音量 ' + String(st.volume) + '%');
    }
    if (typeof st.sleep_minutes === 'number' && st.sleep_minutes > 0) {
      document.getElementById('sleepLabel').textContent = String(st.sleep_minutes) + ' 分钟';
      metaParts.push('定时休眠 ' + String(st.sleep_minutes) + ' 分');
    } else if (st.sleep_minutes === 0) {
      document.getElementById('sleepLabel').textContent = '未开启';
    }
    document.getElementById('remoteMeta').textContent = metaParts.length ? metaParts.join(' · ') : '已连接电脑端，可直接遥控';
  } catch {}
}
async function sendAdmit(customText) {
  const text = customText || document.getElementById('admitText').value.trim();
  if (!text) return toast('请先粘贴链接');
  const r = await fetch('/api/admit', {method:'POST', headers:hdrs(), body:JSON.stringify({text})});
  const j = await r.json();
  toast(j.ok ? '已发送到电脑队列！' : ('失败: ' + (j.error || r.status)));
  if (j.ok && !customText) document.getElementById('admitText').value = '';
  refreshStatus();
}
async function togglePause() {
  const r = await fetch('/api/pause', {method:'POST', headers:hdrs(), body:'{}'});
  const j = await r.json();
  toast(j.ok ? (j.paused ? '电脑队列已暂停' : '电脑队列已继续') : 'PIN 验证失败');
  refreshStatus();
}
async function doSearch() {
  const kw = document.getElementById('kw').value.trim();
  if (!kw) return;
  document.getElementById('searchStatus').textContent = '正在用电脑免代理并发检索中…';
  document.getElementById('results').textContent = '';
  const r = await fetch('/api/search', {method:'POST', headers:hdrs(), body:JSON.stringify({keyword: kw})});
  const j = await r.json();
  if (!j.ok) { document.getElementById('searchStatus').textContent = '搜索失败: ' + (j.error || r.status); return; }
  document.getElementById('searchStatus').textContent = `找到 ${j.hits.length} 条结果（免登优先）`;
  const box = document.getElementById('results');
  j.hits.slice(0, 30).forEach(h => {
    const div = document.createElement('div');
    div.className = 'hit';
    const free = (h.platform === 'lanzou' || h.platform === 'ctfile');
    const head = document.createElement('div');
    const tag = document.createElement('span');
    tag.className = free ? 'tag free' : 'tag';
    tag.textContent = (free ? '★ ' : '') + String(h.platform_label || '');
    const headTitle = document.createElement('b');
    headTitle.textContent = String(h.title || '');
    head.appendChild(tag);
    head.appendChild(headTitle);
    div.appendChild(head);
    const meta = document.createElement('div');
    meta.className = 'muted';
    meta.style.margin = '4px 0';
    meta.textContent = '提取码: ' + String(h.password || '无') + ' · ' + String(h.source_name || '');
    div.appendChild(meta);
    const btn = document.createElement('button');
    btn.textContent = '让电脑下载此项';
    btn.style.marginTop = '4px';
    btn.onclick = () => sendAdmit(h.admit_line);
    div.appendChild(btn);
    box.appendChild(div);
  });
}
async function refreshStatus() {
  try {
    const r = await fetch('/api/status', {headers: hdrs()});
    const j = await r.json();
    if (!j.ok) { document.getElementById('pcStatus').textContent = '请输入正确的 6 位 PIN 查看状态'; return; }
    document.getElementById('pcStatus').textContent =
      `运行中 ${j.running} · 排队 ${j.queued} · 完成 ${j.done} · 总速率 ${j.speed_text} · 队列${j.paused?'已暂停':'运行中'}`;
    refreshTasks();
  } catch {}
}
async function refreshTasks() {
  try {
    const r = await fetch('/api/tasks', {headers: hdrs()});
    const j = await r.json();
    const box = document.getElementById('taskList');
    if (!box) return;
    if (!j.ok || !Array.isArray(j.tasks) || !j.tasks.length) {
      box.textContent = '';
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.style.fontSize = '12px';
      empty.textContent = '暂无活跃或近期任务';
      box.appendChild(empty);
      return;
    }
    box.textContent = '';
    j.tasks.slice(0, 18).forEach(t => {
      const row = document.createElement('div');
      row.className = 'hit';
      const st = String(t.status || '');
      const act = document.createElement('div');
      act.className = 'row';
      act.style.marginTop = '6px';
      const title = document.createElement('div');
      const statusTag = document.createElement('span');
      statusTag.className = 'tag';
      statusTag.textContent = st;
      const titleText = document.createElement('b');
      titleText.textContent = String(t.title || t.id || '');
      title.appendChild(statusTag);
      title.appendChild(titleText);
      const meta = document.createElement('div');
      meta.className = 'muted';
      meta.style.margin = '4px 0 0 0';
      meta.textContent = `${t.platform_label || t.platform || ''} · ${t.progress_text || ''}`;
      row.appendChild(title);
      row.appendChild(meta);
      if (st === 'failed' || st === 'canceled' || st === 'need_login' || st === 'need_verify') {
        const b = document.createElement('button');
        b.textContent = '重试';
        b.onclick = () => taskAction(t.id, 'retry');
        act.appendChild(b);
      } else if (st === 'queued' || st === 'running') {
        const b = document.createElement('button');
        b.className = 'sec';
        b.textContent = '取消';
        b.onclick = () => taskAction(t.id, 'cancel');
        act.appendChild(b);
      }
      if (act.children.length) row.appendChild(act);
      box.appendChild(row);
    });
  } catch {}
}
async function taskAction(id, action) {
  const r = await fetch('/api/task_action', {method:'POST', headers:hdrs(), body:JSON.stringify({id, action})});
  const j = await r.json();
  toast(j.ok ? (action === 'retry' ? '已加入重试队列' : '已取消任务') : ('操作失败: ' + (j.error || r.status)));
  refreshStatus();
}
setInterval(() => { refreshStatus(); refreshRemoteState(); }, 4000);
refreshStatus();
refreshRemoteState();
</script>
</body>
</html>
"""


class LanRemoteServer:
    """Opt-in PIN-protected LAN web server letting a phone queue links and search netdisks via the PC."""

    def __init__(
        self,
        *,
        on_admit: Callable[[str], None] | None = None,
        on_toggle_pause: Callable[[], bool] | None = None,
        status_provider: Callable[[], dict] | None = None,
        search_provider: Callable[[str], list[dict]] | None = None,
        tasks_provider: Callable[[], list[dict]] | None = None,
        task_action_handler: Callable[[str, str], dict] | None = None,
        media_root_provider: Callable[[], str] | None = None,
        remote_state_provider: Callable[[], dict] | None = None,
        remote_action_handler: Callable[[str, dict], dict | None] | None = None,
        remote_callbacks: dict[str, Callable[[dict], dict | None]] | None = None,
        port: int = DEFAULT_LAN_PORT,
        bind_host: str = "0.0.0.0",
    ):
        self._on_admit = on_admit
        self._on_toggle_pause = on_toggle_pause
        self._status_provider = status_provider
        self._search_provider = search_provider
        self._tasks_provider = tasks_provider
        self._task_action_handler = task_action_handler
        self._media_root_provider = media_root_provider
        self._remote_state_provider = remote_state_provider
        self._remote_action_handler = remote_action_handler
        self._remote_callbacks: dict[str, Callable[[dict], dict | None]] = {
            str(k).strip().lower(): fn
            for k, fn in (remote_callbacks or {}).items()
            if callable(fn)
        }
        self._requested_port = int(port)
        self._bind_host = bind_host
        self.pin: str = f"{secrets.randbelow(900000) + 100000}"
        self._pin_limiter = PinAttemptLimiter()
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0
        self.lan_ip: str = "127.0.0.1" if bind_host == "127.0.0.1" else detect_lan_ip()

    @property
    def running(self) -> bool:
        return self._server is not None and self.port > 0

    @property
    def access_url(self) -> str:
        if not self.running:
            return ""
        host = "127.0.0.1" if self._bind_host == "127.0.0.1" else self.lan_ip
        return f"http://{host}:{self.port}/?pin={self.pin}"

    def start(self) -> tuple[str, str]:
        if self.running:
            return self.access_url, self.pin
        self.lan_ip = "127.0.0.1" if self._bind_host == "127.0.0.1" else detect_lan_ip()
        self.pin = f"{secrets.randbelow(900000) + 100000}"
        self._pin_limiter = PinAttemptLimiter()
        remote = self
        html_bytes = (
            _MOBILE_HTML
            .replace("__VER__", __version__)
            .replace("15 大网盘全网聚合", f"{len(ALL_NETDISK_SET)} 大网盘全网聚合")
            .encode("utf-8")
        )

        class _Handler(BaseHTTPRequestHandler):
            def log_message(self, fmt, *args):
                pass

            def _reply_json(self, code: int, body: dict, *, retry_after: int | None = None) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.send_header("Cache-Control", "no-store")
                    if retry_after is not None:
                        self.send_header("Retry-After", str(retry_after))
                    self.end_headers()
                    self.wfile.write(raw)
                except (*_CLIENT_DISCONNECT_ERRORS, OSError):
                    self.close_connection = True

            def _client_ip(self) -> str:
                return str((self.client_address or ("", 0))[0])

            def _authorize(self) -> bool:
                """PIN auth plus per-IP lockout; sends 401/429 itself and returns False on failure."""
                client = self._client_ip()
                wait = remote._pin_limiter.retry_after(client)
                if wait > 0:
                    # Locked: identical response whether the supplied PIN is right or wrong.
                    self._reply_json(429, {"ok": False, "error": "too_many_attempts"},
                                     retry_after=max(1, int(wait + 0.999)))
                    return False
                hdr_pin = str(self.headers.get("X-COZONE-Pin", self.headers.get(LEGACY_PIN_HEADER, ""))).strip()
                qs = parse_qs(urlsplit(self.path).query)
                q_pin = (qs.get("pin") or [""])[0].strip()
                supplied = hdr_pin or q_pin
                if not supplied or not secrets.compare_digest(supplied, remote.pin):
                    remote._pin_limiter.record_failure(client)
                    self._reply_json(401, {"ok": False, "error": "invalid_pin"})
                    return False
                remote._pin_limiter.record_success(client)
                return True

            def _serve_index(self) -> None:
                try:
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html; charset=utf-8")
                    self.send_header("Content-Length", str(len(html_bytes)))
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("X-Content-Type-Options", "nosniff")
                    self.send_header("Referrer-Policy", "no-referrer")
                    self.send_header("Content-Security-Policy", _CONTENT_SECURITY_POLICY)
                    self.end_headers()
                    self.wfile.write(html_bytes)
                except (*_CLIENT_DISCONNECT_ERRORS, OSError):
                    self.close_connection = True

            def do_GET(self):  # noqa: N802
                path = urlsplit(self.path).path
                if path == "/":
                    self._serve_index()
                    return
                if path == "/api/status":
                    if not self._authorize():
                        return
                    info = remote._status_provider() if callable(remote._status_provider) else {}
                    self._reply_json(200, {"ok": True, **dict(info or {})})
                    return
                if path == "/api/remote/state":
                    if not self._authorize():
                        return
                    raw_state = remote._remote_state_provider() if callable(remote._remote_state_provider) else {}
                    state = dict(raw_state) if isinstance(raw_state, dict) else {}
                    body = dict(state)
                    body["ok"] = True
                    body["state"] = state
                    body["supported_actions"] = list(REMOTE_ACTIONS)
                    self._reply_json(200, body)
                    return
                if path == "/api/tasks":
                    if not self._authorize():
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    try:
                        since = float((qs.get("since") or ["0"])[0] or 0.0)
                    except ValueError:
                        since = 0.0
                    items = list(remote._tasks_provider() or []) if callable(remote._tasks_provider) else []
                    if since > 0:
                        items = [t for t in items if float(t.get("updated_at", 0.0) or 0.0) >= since]
                    self._reply_json(200, {"ok": True, "server_ts": time.time(), "tasks": items})
                    return
                if path == "/api/media":
                    if not self._authorize():
                        return
                    root_str = str(remote._media_root_provider() or "") if callable(remote._media_root_provider) else ""
                    if not root_str:
                        self._reply_json(403, {"ok": False, "error": "media_disabled"})
                        return
                    qs = parse_qs(urlsplit(self.path).query)
                    rel_raw = unquote((qs.get("path") or [""])[0]).strip()
                    if not rel_raw:
                        self._reply_json(400, {"ok": False, "error": "missing_path"})
                        return
                    try:
                        base_dir = Path(root_str).resolve()
                        cand = (base_dir / rel_raw).resolve()
                        if not cand.is_relative_to(base_dir) or not cand.is_file():
                            self._reply_json(403, {"ok": False, "error": "forbidden_or_missing"})
                            return
                        fp = open(cand, "rb")
                    except OSError:
                        self._reply_json(404, {"ok": False, "error": "read_failed"})
                        return
                    with fp:
                        try:
                            size = os.fstat(fp.fileno()).st_size
                        except OSError:
                            self._reply_json(404, {"ok": False, "error": "read_failed"})
                            return
                        ctype = mimetypes.guess_type(cand.name)[0] or "application/octet-stream"
                        try:
                            self.send_response(200)
                            self.send_header("Content-Type", ctype)
                            self.send_header("Content-Length", str(size))
                            self.send_header("Accept-Ranges", "bytes")
                            self.end_headers()
                            while True:
                                buf = fp.read(65536)
                                if not buf:
                                    break
                                self.wfile.write(buf)
                        except (*_CLIENT_DISCONNECT_ERRORS, OSError):
                            self.close_connection = True
                    return
                self._reply_json(404, {"ok": False, "error": "not_found"})

            def do_POST(self):  # noqa: N802
                if not self._authorize():
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length < 0 or length > MAX_LAN_BODY:
                    self._reply_json(400, {"ok": False, "error": "invalid_body"})
                    return
                raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else "{}"
                try:
                    data = json.loads(raw) if raw.strip() else {}
                except Exception:
                    self._reply_json(400, {"ok": False, "error": "invalid_json"})
                    return
                path = urlsplit(self.path).path
                if path == "/api/admit":
                    txt = str((data or {}).get("text") or (data or {}).get("url") or "").strip()
                    if not txt:
                        self._reply_json(400, {"ok": False, "error": "empty_text"})
                        return
                    if callable(remote._on_admit):
                        remote._on_admit(txt[:16384])
                    self._reply_json(200, {"ok": True})
                    return
                if path == "/api/pause":
                    paused = bool(remote._on_toggle_pause()) if callable(remote._on_toggle_pause) else False
                    self._reply_json(200, {"ok": True, "paused": paused})
                    return
                if path == "/api/search":
                    kw = str((data or {}).get("keyword") or "").strip()
                    if not kw:
                        self._reply_json(400, {"ok": False, "error": "empty_keyword"})
                        return
                    hits = remote._search_provider(kw) if callable(remote._search_provider) else []
                    self._reply_json(200, {"ok": True, "hits": hits})
                    return
                if path == "/api/task_action":
                    tid = str((data or {}).get("id") or "").strip()
                    action = str((data or {}).get("action") or "").strip().lower()
                    if not tid or action not in ("retry", "cancel"):
                        self._reply_json(400, {"ok": False, "error": "invalid_task_action"})
                        return
                    if not callable(remote._task_action_handler):
                        self._reply_json(501, {"ok": False, "error": "unsupported"})
                        return
                    res = dict(remote._task_action_handler(tid, action) or {})
                    ok = bool(res.get("ok", True))
                    self._reply_json(200 if ok else 400, {"ok": ok, **res})
                    return
                if path == "/api/remote/action":
                    payload_obj = data if isinstance(data, dict) else {}
                    action = str(payload_obj.get("action") or "").strip().lower()
                    if action not in REMOTE_ACTION_SET:
                        self._reply_json(
                            400,
                            {
                                "ok": False,
                                "error": "invalid_remote_action",
                                "supported_actions": list(REMOTE_ACTIONS),
                            },
                        )
                        return
                    if isinstance(payload_obj.get("payload"), dict):
                        params = dict(payload_obj["payload"])
                    else:
                        params = {k: v for k, v in payload_obj.items() if k != "action"}
                    cb = remote._remote_callbacks.get(action)
                    if callable(cb):
                        raw_res = cb(params)
                    elif callable(remote._remote_action_handler):
                        raw_res = remote._remote_action_handler(action, params)
                    else:
                        self._reply_json(501, {"ok": False, "error": "unsupported", "action": action})
                        return
                    res = dict(raw_res) if isinstance(raw_res, dict) else {}
                    ok = bool(res.get("ok", True))
                    resp_body = dict(res)
                    resp_body["ok"] = ok
                    resp_body["action"] = action
                    self._reply_json(200 if ok else 400, resp_body)
                    return
                self._reply_json(404, {"ok": False, "error": "not_found"})

        try:
            srv = _LanHTTPServer((self._bind_host, self._requested_port), _Handler)
        except OSError:
            srv = _LanHTTPServer((self._bind_host, 0), _Handler)
        self._server = srv
        self.port = int(srv.server_address[1])
        self._thread = threading.Thread(target=srv.serve_forever, name="COZONELanRemote", daemon=True)
        self._thread.start()
        return self.access_url, self.pin

    def stop(self) -> None:
        srv, self._server = self._server, None
        th, self._thread = self._thread, None
        self.port = 0
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
            try:
                srv.server_close()
            except Exception:
                pass
        if th is not None and th is not threading.current_thread() and th.is_alive():
            th.join(timeout=2.0)
