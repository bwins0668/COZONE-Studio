"""Localhost token-authenticated HTTP bridge & Manifest V3 companion extension generator for Chrome/Edge takeover."""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import json
import logging
from pathlib import Path
import re
import secrets
import socket
import socketserver
import sys
import threading
from typing import Any, Callable

from .. import __version__
from . import durable
from .settings import app_dir

_log = logging.getLogger("cozone.browser_bridge")

DEFAULT_BRIDGE_PORT = 19765
BRIDGE_STATE_FILE = "browser_bridge.json"
MAX_BRIDGE_BODY = 256 * 1024
_CTRL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")


def _strip_ctrl(value: Any, limit: int) -> str:
    return _CTRL_CHAR_RE.sub("", str(value or ""))[:limit]


def _is_valid_bridge_token(value: Any) -> bool:
    if not isinstance(value, str):
        return False
    tok = value.strip()
    if len(tok) < 16:
        return False
    return not any(ch.isspace() or ord(ch) < 32 for ch in tok)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    writer = getattr(durable, "atomic_write_json", None)
    if callable(writer):
        writer(path, payload)
        return
    durable.atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def verify_bearer_token(auth_header: str | None, expected_token: str) -> bool:
    """Validate an HTTP ``Authorization: Bearer <token>`` header in constant time via :func:`hmac.compare_digest`."""
    if not isinstance(expected_token, str) or not expected_token:
        return False
    if not isinstance(auth_header, str):
        return False
    auth = auth_header.strip()
    scheme, sep, rest = auth.partition(" ")
    if not sep or scheme.lower() != "bearer":
        return False
    supplied = rest.strip()
    if not supplied:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected_token.encode("utf-8"))


def load_or_create_bridge_token(base_dir: Path | None = None) -> str:
    """Return a stable per-user secret bearer token stored in %APPDATA%\\COZONE\\browser_bridge.json."""
    root = Path(base_dir) if base_dir is not None else app_dir()
    p = root / BRIDGE_STATE_FILE
    existed = False
    try:
        if p.is_file():
            existed = True
            data = json.loads(p.read_text(encoding="utf-8-sig"))
            raw_tok = data.get("token") if isinstance(data, dict) else None
            if _is_valid_bridge_token(raw_tok):
                return raw_tok.strip()
    except Exception:
        pass
    tok = secrets.token_urlsafe(24)
    if existed:
        _log.warning("browser_bridge state file invalid or corrupt; regenerating token")
    try:
        root.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(p, {"token": tok, "schema": 1})
    except OSError as exc:
        _log.warning("browser_bridge state persist failed: %s", type(exc).__name__)
    return tok


class _BridgeHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer that suppresses traceback dumps to stderr and skips blocking reverse DNS."""

    daemon_threads = True
    allow_reuse_address = False
    block_on_close = False

    def server_bind(self) -> None:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        # Bypass HTTPServer.server_bind()'s blocking Windows socket.getfqdn("127.0.0.1") lookup.
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = str(host)
        self.server_port = int(port)

    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        _log.warning("browser_bridge request error: %s", type(exc).__name__ if exc is not None else "unknown")


class BrowserBridgeServer:
    """Loopback-only (127.0.0.1) authenticated JSON RPC server receiving browser download takeovers."""

    def __init__(
        self,
        *,
        on_takeover: Callable[[dict], None] | None = None,
        on_admit: Callable[[str, str], None] | None = None,
        port: int = DEFAULT_BRIDGE_PORT,
        token: str | None = None,
        base_dir: Path | None = None,
    ):
        self._on_takeover = on_takeover
        self._on_admit = on_admit
        self._requested_port = int(port)
        self.token = token or load_or_create_bridge_token(base_dir)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

    def __repr__(self) -> str:
        return f"<BrowserBridgeServer port={self.port} running={self.running}>"

    @property
    def running(self) -> bool:
        return self._server is not None and self.port > 0

    def start(self) -> int:
        if self.running:
            return self.port
        bridge = self

        class _Handler(BaseHTTPRequestHandler):
            timeout = 5.0

            def log_message(self, fmt, *args):
                pass

            def log_error(self, fmt, *args):
                pass

            def _cors_headers(self) -> None:
                origin = str(self.headers.get("Origin") or "").strip()
                if origin.startswith(("chrome-extension://", "edge-extension://", "moz-extension://")):
                    self.send_header("Access-Control-Allow-Origin", origin)
                    self.send_header("Access-Control-Allow-Headers", "Authorization, Content-Type")
                    self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")

            def _reply(self, status: int, body: dict) -> None:
                raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
                try:
                    self.send_response(status)
                    self._cors_headers()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    self.close_connection = True

            def send_error(self, code, message=None, explain=None):  # noqa: D401
                status = int(code)
                raw = json.dumps({"ok": False, "error": "request_error", "status": status}).encode("utf-8")
                try:
                    self.send_response(status)
                    self._cors_headers()
                    self.send_header("Content-Type", "application/json; charset=utf-8")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    if self.command != "HEAD" and status >= 200 and status not in (204, 304):
                        self.wfile.write(raw)
                except OSError:
                    pass

            def _authorized(self) -> bool:
                return verify_bearer_token(self.headers.get("Authorization"), bridge.token)

            def do_OPTIONS(self):  # noqa: N802
                self.send_response(204)
                self._cors_headers()
                self.end_headers()

            def do_GET(self):  # noqa: N802
                if self.path.split("?", 1)[0] == "/api/v1/ping":
                    self._reply(200, {"ok": True, "app": "COZONE", "version": __version__, "port": bridge.port})
                    return
                self._reply(404, {"ok": False, "error": "not_found"})

            def do_POST(self):  # noqa: N802
                if not self._authorized():
                    _log.debug("browser_bridge rejected unauthorized request")
                    self._reply(401, {"ok": False, "error": "unauthorized"})
                    return
                try:
                    length = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    length = 0
                if length <= 0 or length > MAX_BRIDGE_BODY:
                    self._reply(400, {"ok": False, "error": "invalid_body_size"})
                    return
                try:
                    data = json.loads(self.rfile.read(length).decode("utf-8"))
                except Exception:
                    self._reply(400, {"ok": False, "error": "invalid_json"})
                    return
                if not isinstance(data, dict):
                    self._reply(400, {"ok": False, "error": "body_must_be_object"})
                    return
                path = self.path.split("?", 1)[0]
                if path == "/api/v1/takeover":
                    url = str(data.get("url") or "").strip()
                    if not url.startswith(("http://", "https://")):
                        self._reply(400, {"ok": False, "error": "invalid_url"})
                        return
                    try:
                        from .task_state import validate_rebind_source_url

                        url = validate_rebind_source_url(url)
                    except ValueError:
                        self._reply(400, {"ok": False, "error": "invalid_url"})
                        return
                    try:
                        total_bytes = max(0, int(data.get("total_bytes") or 0))
                    except (TypeError, ValueError):
                        total_bytes = 0
                    payload = {
                        "url": url[:8192],
                        "filename": _strip_ctrl(data.get("filename"), 256),
                        "mime": _strip_ctrl(data.get("mime"), 128),
                        "referer": _strip_ctrl(data.get("referer"), 2048),
                        "cookie": _strip_ctrl(data.get("cookie"), 16384),
                        "user_agent": _strip_ctrl(data.get("user_agent"), 512),
                        "page_title": _strip_ctrl(data.get("page_title"), 512),
                        "total_bytes": total_bytes,
                    }
                    if callable(bridge._on_takeover):
                        try:
                            bridge._on_takeover(payload)
                        except Exception as exc:
                            _log.warning("browser_bridge takeover handler failed: %s", type(exc).__name__)
                            self._reply(500, {"ok": False, "error": "internal_error"})
                            return
                    self._reply(200, {"ok": True, "accepted": True})
                    return
                if path == "/api/v1/admit":
                    text = str(data.get("text") or data.get("url") or "").strip()
                    pwd = str(data.get("password") or "").strip()[:32]
                    if not text:
                        self._reply(400, {"ok": False, "error": "empty_text"})
                        return
                    if callable(bridge._on_admit):
                        try:
                            bridge._on_admit(text[:16384], pwd)
                        except Exception as exc:
                            _log.warning("browser_bridge admit handler failed: %s", type(exc).__name__)
                            self._reply(500, {"ok": False, "error": "internal_error"})
                            return
                    self._reply(200, {"ok": True, "accepted": True})
                    return
                self._reply(404, {"ok": False, "error": "not_found"})

        try:
            srv = _BridgeHTTPServer(("127.0.0.1", self._requested_port), _Handler)
        except OSError:
            srv = _BridgeHTTPServer(("127.0.0.1", 0), _Handler)
        self._server = srv
        self.port = int(srv.server_address[1])
        self._thread = threading.Thread(target=srv.serve_forever, name="COZONEBridge", daemon=True)
        self._thread.start()
        return self.port

    def stop(self) -> None:
        srv, self._server = self._server, None
        thread, self._thread = self._thread, None
        self.port = 0
        if srv is not None:
            try:
                srv.shutdown()
                srv.server_close()
            except Exception:
                pass
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)


def export_companion_extension(dest_dir: str | Path, *, port: int, token: str) -> Path:
    """Write a ready-to-load Chrome/Edge Manifest V3 companion extension bound to this local bridge."""
    out = Path(dest_dir)
    out.mkdir(parents=True, exist_ok=True)

    manifest = {
        "manifest_version": 3,
        "name": "下载助手",
        "version": __version__,
        "description": "扫描网盘链接与提取码，或将 Chrome/Edge 网页下载及其 Cookie 交给本机程序以 4 线程下载。",
        "permissions": ["downloads", "cookies", "contextMenus", "storage", "activeTab", "scripting"],
        "host_permissions": ["<all_urls>"],
        "background": {"service_worker": "background.js"},
        "action": {"default_popup": "popup.html", "default_title": "下载助手"},
    }
    _atomic_write_json(out / "manifest.json", manifest)

    bg_js = f"""// Download Companion Extension (Manifest V3)
const DEFAULT_PORT = {int(port)};
const DEFAULT_TOKEN = {json.dumps(str(token))};

async function getConfig() {{
  const cfg = await chrome.storage.local.get({{
    port: DEFAULT_PORT,
    token: DEFAULT_TOKEN,
    autoTakeover: false,
    minBytes: 1048576
  }});
  return cfg;
}}

async function cookieHeaderFor(url) {{
  try {{
    const list = await chrome.cookies.getAll({{ url }});
    return list.map(c => `${{c.name}}=${{c.value}}`).join('; ');
  }} catch {{
    return '';
  }}
}}

async function postBridge(path, payload) {{
  const cfg = await getConfig();
  const res = await fetch(`http://127.0.0.1:${{cfg.port}}${{path}}`, {{
    method: 'POST',
    headers: {{
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${{cfg.token}}`
    }},
    body: JSON.stringify(payload)
  }});
  return res.ok;
}}

chrome.runtime.onInstalled.addListener(() => {{
  chrome.contextMenus.create({{
    id: 'og-takeover-link',
    title: '用下载助手接管下载',
    contexts: ['link', 'video', 'audio', 'image']
  }});
  chrome.contextMenus.create({{
    id: 'og-send-page',
    title: '发送页面或网盘链接到下载助手',
    contexts: ['page']
  }});
}});

chrome.contextMenus.onClicked.addListener(async (info, tab) => {{
  const pageUrl = (tab && tab.url) || info.pageUrl || '';
  if (info.menuItemId === 'og-takeover-link') {{
    const url = info.linkUrl || info.srcUrl || '';
    if (!url) return;
    const cookie = await cookieHeaderFor(url);
    await postBridge('/api/v1/takeover', {{
      url,
      referer: pageUrl,
      cookie,
      user_agent: navigator.userAgent
    }}).catch(() => {{}});
  }} else if (info.menuItemId === 'og-send-page' && pageUrl) {{
    await postBridge('/api/v1/admit', {{ url: pageUrl }}).catch(() => {{}});
  }}
}});

chrome.downloads.onCreated.addListener(async (item) => {{
  const cfg = await getConfig();
  if (!cfg.autoTakeover) return;
  const url = item.finalUrl || item.url || '';
  if (!/^https?:\\/\\//i.test(url)) return;
  if (item.fileSize > 0 && item.fileSize < (cfg.minBytes || 0)) return;
  const cookie = await cookieHeaderFor(url);
  const ok = await postBridge('/api/v1/takeover', {{
    url,
    filename: item.filename || '',
    mime: item.mime || '',
    referer: item.referrer || '',
    cookie,
    user_agent: navigator.userAgent,
    total_bytes: item.fileSize > 0 ? item.fileSize : 0
  }}).catch(() => false);
  if (ok) {{
    try {{
      await chrome.downloads.cancel(item.id);
      await chrome.downloads.erase({{ id: item.id }});
    }} catch {{}}
  }}
}});
"""
    durable.atomic_write_text(out / "background.js", bg_js, encoding="utf-8")

    popup_html = """<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<style>
  body { font-family: system-ui, "Microsoft YaHei", sans-serif; width: 280px; margin: 12px; background: #141821; color: #e5e7eb; }
  h3 { margin: 0 0 8px 0; font-size: 14px; }
  .row { display: flex; align-items: center; justify-content: space-between; margin: 8px 0; font-size: 12px; }
  button { width: 100%; padding: 8px; border: 0; border-radius: 6px; background: #3b82f6; color: #fff; cursor: pointer; margin-top: 6px; font-weight: 600; }
  button.secondary { background: #263042; }
  #status { font-size: 12px; color: #94a3b8; margin-top: 8px; }
</style>
</head>
<body>
  <h3>浏览器下载助手</h3>
  <div class="row">
    <label><input type="checkbox" id="autoCb"> 自动接管大文件下载 (>1MB)</label>
  </div>
  <button id="scanPage">扫描页内 15 大网盘 / 磁力 / 提取码 + 解压密码</button>
  <div id="scanBox" style="max-height:170px;overflow:auto;margin-top:6px;font-size:11px;"></div>
  <button id="sendScanned" style="display:none;background:#16a34a;">发送所选链接</button>
  <button id="sendPage" class="secondary">发送当前网页</button>
  <button id="pingBtn" class="secondary">检测连接</button>
  <div id="status">正在检测连接…</div>
  <script src="popup.js"></script>
</body>
</html>
"""
    durable.atomic_write_text(out / "popup.html", popup_html, encoding="utf-8")

    popup_js = f"""const DEFAULT_PORT = {int(port)};
const DEFAULT_TOKEN = {json.dumps(str(token))};

async function cfg() {{
  return chrome.storage.local.get({{ port: DEFAULT_PORT, token: DEFAULT_TOKEN, autoTakeover: false }});
}}

async function checkPing() {{
  const c = await cfg();
  const el = document.getElementById('status');
  try {{
    const r = await fetch(`http://127.0.0.1:${{c.port}}/api/v1/ping`);
    const j = await r.json();
    el.textContent = j.ok ? `已连接 · v${{j.version}} (:${{j.port}})` : '连接异常';
    el.style.color = j.ok ? '#22c55e' : '#ef4444';
  }} catch {{
    el.textContent = '未连接，请启动本机程序';
    el.style.color = '#f59e0b';
  }}
}}

document.addEventListener('DOMContentLoaded', async () => {{
  const c = await cfg();
  const cb = document.getElementById('autoCb');
  cb.checked = !!c.autoTakeover;
  cb.addEventListener('change', () => chrome.storage.local.set({{ autoTakeover: cb.checked }}));
  document.getElementById('pingBtn').addEventListener('click', checkPing);
  document.getElementById('scanPage').addEventListener('click', async () => {{
    const [tab] = await chrome.tabs.query({{ active: true, currentWindow: true }});
    if (!tab || !tab.id) return;
    const el = document.getElementById('status');
    try {{
      const [res] = await chrome.scripting.executeScript({{
        target: {{ tabId: tab.id }},
        func: () => {{
          const re = /https?:\\/\\/(?:(?:pan|yun)\\.baidu\\.com\\/s\\/|(?:pan\\.)?quark\\.cn\\/s\\/|(?:www\\.)?(?:alipan|aliyundrive)\\.com\\/s\\/|drive\\.uc\\.cn\\/s\\/|(?:www\\.)?123(?:pan|684|865|912)\\.(?:com|cn)\\/s\\/|pan\\.(?:xunlei|xlpan)\\.com\\/s\\/|xlpan\\.com\\/s\\/|[a-z0-9.-]*(?:lanzou[a-z0-9-]*|lan[zs]o[ux]|lanzn|woozooo)\\.(?:com|cn|net|org)\\/|[a-z0-9.-]*(?:ctfile|ctcontents|474b|545c|72k|089u|n802|u062|url\\d+)\\.(?:com|net|cn)\\/|cloud\\.189\\.cn\\/|(?:yun|caiyun)\\.139\\.com\\/|(?:www\\.)?(?:mypikpak\\.(?:com|net)|pikpak\\.me)\\/s\\/|gofile\\.io\\/d\\/|pixeldrain\\.com\\/[ul]\\/|(?:www\\.)?(?:mediafire\\.com|mfi\\.re)\\/|drive\\.google\\.com\\/(?:file\\/d|drive\\/folders|open)\\/?)[^\\s"'<>]+|magnet:\\?xt=urn:btih:[^\\s"'<>]+|ed2k:\\/\\/\\|file\\|[^\\s"'<>]+\\|\\//gi;
          const pwdRe = /(?:提取码|访问码|密码|pwd)\\s*[:：=]?\\s*([A-Za-z0-9]{{3,12}})/i;
          const unpackRe = /(?:解压密码|解压码|unpack(?:\\s*pwd)?)\\s*[:：=]?\\s*([^\\s"'<>，。；,;\\/]{{2,24}})/i;
          const text = document.body ? document.body.innerText : '';
          const hrefs = Array.from(document.querySelectorAll('a[href]')).map(a => a.href);
          const found = new Map();
          const lines = text.split(/\\r?\\n/);
          for (let idx = 0; idx < lines.length; idx++) {{
            const line = lines[idx];
            const urls = line.match(re) || [];
            if (!urls.length) continue;
            const win = [lines[idx - 1] || '', line, lines[idx + 1] || ''].join(' ');
            const pm = line.match(pwdRe) || win.match(pwdRe);
            const um = line.match(unpackRe) || win.match(unpackRe);
            for (const u of urls) {{
              if (!found.has(u)) {{
                found.set(u, {{
                  pwd: pm ? pm[1] : '',
                  unpack: um ? um[1] : ''
                }});
              }}
            }}
          }}
          for (const h of hrefs) {{
            const m = h.match(re);
            if (m && !found.has(m[0])) found.set(m[0], {{ pwd: '', unpack: '' }});
          }}
          return Array.from(found.entries()).slice(0, 60).map(([url, meta]) => ({{
            url,
            pwd: meta.pwd || '',
            unpack: meta.unpack || ''
          }}));
        }}
      }});
      const list = (res && res.result) || [];
      const box = document.getElementById('scanBox');
      box.textContent = '';
      if (!list.length) {{
        el.textContent = '当前页面未发现网盘、磁力或 eD2k 链接';
        document.getElementById('sendScanned').style.display = 'none';
        return;
      }}
      list.forEach((it, idx) => {{
        const row = document.createElement('label');
        row.style.cssText = 'display:block;margin:4px 0;word-break:break-all;';
        let line = it.url;
        if (it.pwd) line += ` 提取码: ${{it.pwd}}`;
        if (it.unpack) line += ` 解压密码: ${{it.unpack}}`;
        const cb = document.createElement('input');
        cb.type = 'checkbox';
        cb.className = 'scItem';
        cb.checked = true;
        cb.value = line;
        const span = document.createElement('span');
        span.textContent = ` ${{line}}`;
        row.appendChild(cb);
        row.appendChild(span);
        box.appendChild(row);
      }});
      document.getElementById('sendScanned').style.display = 'block';
      el.textContent = `扫描到 ${{list.length}} 条网盘/磁力链接`;
    }} catch (e) {{
      el.textContent = '当前页面无法扫描（系统内置页不支持）';
    }}
  }});
  document.getElementById('sendScanned').addEventListener('click', async () => {{
    const lines = Array.from(document.querySelectorAll('.scItem:checked')).map(c => c.value);
    if (!lines.length) return;
    const cc = await cfg();
    const r = await fetch(`http://127.0.0.1:${{cc.port}}/api/v1/admit`, {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json', 'Authorization': `Bearer ${{cc.token}}` }},
      body: JSON.stringify({{ text: lines.join('\\n') }})
    }}).catch(() => null);
    document.getElementById('status').textContent = (r && r.ok) ? `已发送 ${{lines.length}} 条链接` : '发送失败';
  }});
  document.getElementById('sendPage').addEventListener('click', async () => {{
    const [tab] = await chrome.tabs.query({{ active: true, currentWindow: true }});
    if (!tab || !tab.url) return;
    const cc = await cfg();
    const r = await fetch(`http://127.0.0.1:${{cc.port}}/api/v1/admit`, {{
      method: 'POST',
      headers: {{ 'Content-Type': 'application/json', 'Authorization': `Bearer ${{cc.token}}` }},
      body: JSON.stringify({{ url: tab.url }})
    }}).catch(() => null);
    document.getElementById('status').textContent = (r && r.ok) ? '已加入下载队列' : '发送失败，请确认本机程序已启动';
  }});
  checkPing();
}});
"""
    durable.atomic_write_text(out / "popup.js", popup_js, encoding="utf-8")

    readme = (
        "Chrome / Edge 下载助手安装说明：\n"
        "1. 打开 Chrome (chrome://extensions) 或 Edge (edge://extensions)。\n"
        "2. 打开右上角「开发者模式」。\n"
        "3. 点击「加载已解压的扩展程序」，选择当前文件夹即可。\n"
        "4. 在网页右键链接选择「用下载助手接管下载」，或在扩展弹窗中开启自动接管大文件。\n"
    )
    durable.atomic_write_text(out / "README.txt", readme, encoding="utf-8")
    return out
