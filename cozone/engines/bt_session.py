"""BitTorrent sessions (v0.14): the one factory of ``libtorrent.session`` objects in COZONE (:func:`open_session`) -
the engine's, ``bt_selftest``'s and the tests' - with the settings pack, the alert pump, the DHT nodes and the
bottleneck hints.  libtorrent 2.0.15's Python binding; every name used here was checked against it.

The loopback rule the factory enforces, before a session exists (:func:`check_session`):

* ``OG_BT_LOOPBACK=1`` in the environment (tests/conftest.py sets it for the test session, so every child process
  of the suite has it; the e2e World sets it for its children) forces
  - listening on 127.0.0.1 only, and 127.0.0.1 as the outgoing interface (the factory picks these interfaces itself
    in that mode);
  - DHT, LSD (本地发现), UPnP and NAT-PMP off, no DHT bootstrap nodes (and no saved DHT nodes loaded);
  - trackers, web seeds, peers, a proxy or an I2P router on 127.0.0.1 only - checked before the session exists and
    again for every torrent added to it (:meth:`BtSession.add_torrent`: what libtorrent itself read from the magnet,
    the resume data and the .torrent, e.g. an ``announce`` behind a broken announce-list, ``httpseeds``).
  A session whose options or torrent break one of these is refused (:class:`LoopbackRefused`), never started with
  the rule quietly applied.  In that mode the session also gets an IP filter that blocks every address but
  127.0.0.1, and every alert is audited: one that names another address stops it (:meth:`BtSession.alerts`).
* Under pytest (``PYTEST_CURRENT_TEST`` set, which child processes inherit) without the switch every session is
  refused: a child the suite starts with a hand-built environment cannot reach the internet either.
* Without both (a normal run) the BT settings apply as they are (``TaskOptions.bt``).

The suite's socket guard covers Python sockets of the pytest process only; libtorrent's native sockets in a
``--worker`` child bypass it, which is why the rule lives in production code.

What every session gets (:func:`settings_for`): IPv4 only (IPv6 addresses blocked), always direct (no proxy, never
the system's or Clash's), a random listen port unless ``port`` is set, encryption from ``encryption`` (enabled =
允许, not forced), the upload cap counting payload only (``rate_limit_ip_overhead`` off: TCP acknowledgements of a
fast download would otherwise eat a 1 MB/s cap and throttle the download), the caps applying to peers on the local
network as well (``ignore_limits_on_local_network`` off), request / disk queues sized for 1 Gbps, a 10 MB limit on
a magnet's metadata, a short tracker goodbye (the 8 s stop grace), outgoing connections over TCP (libtorrent's uTP
is far slower at these rates; incoming uTP is still taken).

v0.44 (the built-in BT revival, gate: core/bt_policy.py): a normal-run torrent additionally gets the stable public
trackers of :data:`PUBLIC_TRACKERS` appended (deduplicated) when ``Settings.bt_extra_trackers`` is on - never in
loopback mode (the rule above refuses any non-127.0.0.1 endpoint) and never for a private torrent (its own trackers
only); ``bt_extra_trackers`` off keeps the old behaviour (the torrent's own sources only).  An explicit bool
``options.bt['sequential']`` sets / clears ``torrent_flags.sequential_download`` at :meth:`BtSession.add_torrent`.
"""
from __future__ import annotations

# v0.44: the native session factory is live again behind the single-point policy gate (core/bt_policy.py).

import json
import logging
import os
import socket
import time
from typing import Iterable, Mapping, Optional
from urllib.parse import urlsplit

from ..core.errors import PermanentError

_log = logging.getLogger("cozone.bt_session")

LOOPBACK_ENV = "OG_BT_LOOPBACK"
LOOPBACK_HOST = "127.0.0.1"
PYTEST_ENV = "PYTEST_CURRENT_TEST"
MB = 1024 * 1024
# the DHT's usual routers (bootstrap only)
BOOTSTRAP_NODES = ("dht.libtorrent.org:25401", "router.bittorrent.com:6881", "router.utorrent.com:6881",
                   "dht.transmissionbt.com:6881")
# v0.44: stable public trackers appended to a normal-run torrent when Settings.bt_extra_trackers is on
# (deduplicated against the torrent's own; never in loopback mode, never for a private torrent)
PUBLIC_TRACKERS = (
    "https://tracker.opentrackr.org:443/announce",
    "udp://tracker.opentrackr.org:6969/announce",
    "https://open.tracker.cl:443/announce",
    "udp://open.demonii.com:1337/announce",
    "https://tracker.torrent.eu.org:451/announce",
    "udp://exodus.desync.com:6969/announce",
    "https://tracker.moeking.me:6969/announce",
    "udp://tracker.theoks.net:6969/announce",
    "udp://open.stealth.si:80/announce",
    "udp://explodie.org:6969/announce",
)
DHT_NODES_MAX = 200                   # nodes kept in bt\dht_nodes.dat
MAX_METADATA = 10 * MB                # a magnet's metadata above this is refused (as a .torrent above 10 MB)
REQUEST_QUEUE = 1500                  # outstanding block requests per peer (1 Gbps at a 200 ms round trip)
DISK_QUEUE = 8 * MB                   # bytes waiting for the disk before peers stop reading
BT_MISSING = "无法加载 BT 引擎，请重新安装应用"

# the bottleneck hints (``transfer``'s ``hint``; G3 shows them)
HINT_DISK = "磁盘跟不上"
HINT_UPLOAD = "上传限速太低拖慢下载"
HINT_CONNECTIONS = "连接数到上限"
HINT_NO_PEERS = "没有可用的节点"
HINT_HOLD = 30.0                      # seconds a hint stays after its last sign
BLOCK, BLOCK_HEADER = 16 * 1024, 13      # a piece message: 16 KiB of data after its 13-byte header


class LoopbackRefused(PermanentError):
    """A session the loopback rule does not allow (the message says which part).  A PermanentError: the task that
    asked for it ends at once (no retry), never as a platform failure."""


def loopback_forced(env: Optional[Mapping[str, str]] = None) -> bool:
    """``OG_BT_LOOPBACK=1`` is set."""
    return (os.environ if env is None else env).get(LOOPBACK_ENV) == "1"


def endpoint_host(endpoint: str) -> str:
    """The host of a tracker / web seed URL (``udp://h:p/announce``) or a peer (``h:p``, ``[v6]:p``), lower case.  A
    URL whose authority (up to its first '/', as libtorrent reads it) holds user info, a query, a fragment, a backslash
    or white space gives that whole authority: libtorrent and Python find different hosts in it, so it is never taken
    for 127.0.0.1."""
    s = str(endpoint or "").strip()
    try:
        if "://" in s:
            auth = s.split("://", 1)[1].split("/", 1)[0]
            if any(c in auth for c in "@?#\\") or any(c.isspace() for c in auth):
                return auth.lower()
            return (urlsplit(s).hostname or "").lower()
        if s.startswith("["):
            return s[1:s.find("]")].lower() if "]" in s else ""
        return s.rsplit(":", 1)[0].lower() if s.count(":") == 1 else s.lower()
    except ValueError:
        return ""


def check_session(*, listen: str, outgoing: str, dht: bool, lsd: bool, upnp: bool, natpmp: bool,
                  bootstrap: Iterable[str] = (), endpoints: Iterable[str] = (),
                  env: Optional[Mapping[str, str]] = None) -> None:
    """Raise :class:`LoopbackRefused` when a session with these settings must not start (module docstring).
    ``listen``: the listen interface ("127.0.0.1:0", "0.0.0.0:6881" ...), ``outgoing``: the outgoing interface ('' =
    any), ``bootstrap``: DHT bootstrap nodes, ``endpoints``: every tracker, web seed and peer it would contact."""
    env = os.environ if env is None else env
    if not loopback_forced(env):
        if env.get(PYTEST_ENV):
            raise LoopbackRefused(f"BT 会话被拒绝：{PYTEST_ENV} is set but {LOOPBACK_ENV}=1 is not: no BitTorrent "
                                  "session in tests")
        return
    bad = []
    if endpoint_host(listen) != LOOPBACK_HOST:
        bad.append(f"listen {listen!r}")
    if str(outgoing or "").strip() != LOOPBACK_HOST:
        bad.append(f"outgoing interface {outgoing!r}")
    bad += [name for name, on in (("dht", dht), ("lsd", lsd), ("upnp", upnp), ("natpmp", natpmp)) if on]
    nodes = [n for n in bootstrap if str(n).strip()]
    if nodes:
        bad.append(f"dht bootstrap nodes {nodes[:3]!r}")
    far = [e for e in endpoints if endpoint_host(e) != LOOPBACK_HOST]
    if far:
        bad.append(f"endpoints off 127.0.0.1 {far[:3]!r}")
    if bad:
        raise LoopbackRefused(f"BT 会话被拒绝：{LOOPBACK_ENV}=1 allows 127.0.0.1 only: " + ", ".join(bad))


def check_endpoints(endpoints: Iterable[str], env: Optional[Mapping[str, str]] = None) -> None:
    """The loopback rule for what a torrent brings into an open session (:func:`torrent_endpoints`): under the switch
    every tracker, web seed, peer and DHT node must be on 127.0.0.1, else :class:`LoopbackRefused`; under pytest
    without the switch nothing at all; without both no check."""
    env = os.environ if env is None else env
    if not loopback_forced(env):
        if env.get(PYTEST_ENV):
            raise LoopbackRefused(f"BT 会话被拒绝：{PYTEST_ENV} is set but {LOOPBACK_ENV}=1 is not: no BitTorrent "
                                  "session in tests")
        return
    far = [str(e) for e in endpoints if endpoint_host(str(e)) != LOOPBACK_HOST]
    if far:
        raise LoopbackRefused(f"BT 会话被拒绝：{LOOPBACK_ENV}=1 allows 127.0.0.1 only: endpoints off 127.0.0.1 "
                              f"{far[:3]!r}")


def _ep(pair) -> str:
    """An (ip, port) pair of the binding as 'ip:port' (an IPv6 address in brackets)."""
    host, port = (tuple(pair) + ("", ""))[:2]
    host = str(host)
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def torrent_endpoints(atp) -> list[str]:
    """Everything libtorrent would contact for the ``add_torrent_params`` ``atp``, as libtorrent itself read it: its
    trackers, web seeds (BEP 19 and BEP 17), peers and DHT nodes, also those of its resume data and its .torrent
    (``atp.ti``: announce-list / announce, url-list, httpseeds, nodes)."""
    out = [str(t) for t in getattr(atp, "trackers", None) or ()]
    out += [str(u) for u in getattr(atp, "url_seeds", None) or ()]
    out += [str(u) for u in getattr(atp, "http_seeds", None) or ()]
    out += [_ep(p) for p in getattr(atp, "peers", None) or ()]
    out += [_ep(n) for n in getattr(atp, "dht_nodes", None) or ()]
    ti = getattr(atp, "ti", None)
    if ti is not None:
        out += [str(a.url) for a in ti.trackers()]
        out += [str(w.get("url", "")) for w in ti.web_seeds()]
        out += [_ep(n) for n in ti.nodes()]
    return [e for e in out if e.strip()]


def libtorrent():
    """The libtorrent module; a PermanentError (「BT 引擎缺失」) when it cannot be loaded."""
    from ..core.bt_policy import require_bt_available

    require_bt_available()
    try:
        import libtorrent as lt
    except (ImportError, OSError, RuntimeError) as e:
        raise PermanentError(f"{BT_MISSING}（{type(e).__name__}: {e}）") from e
    return lt


# ====================================================================== settings
DEFAULTS = {"down_kb": 0, "up_kb": 1024, "port": 0, "upnp": False, "dht": True, "pex": True, "lsd": True,
            "encryption": "enabled", "connections": 500}


def _int(v, default: int, lo: int, hi: int) -> int:
    if isinstance(v, bool) or not isinstance(v, int):
        return default
    return v if lo <= v <= hi else default


def options(opts: Optional[Mapping] = None) -> dict:
    """The session options of ``opts`` (``TaskOptions.bt``-like: down_kb, up_kb, port, upnp, dht, pex, lsd,
    encryption, connections), every missing or junk value its default.  v0.44: an explicit bool ``sequential``
    is kept as-is (missing / junk: the key stays absent, so a resume's own flag is never rewritten)."""
    o = dict(opts or {})
    out = dict(DEFAULTS)
    out["down_kb"] = _int(o.get("down_kb"), 0, 0, 2_000_000)
    out["up_kb"] = _int(o.get("up_kb"), 1024, 0, 2_000_000)
    out["port"] = _int(o.get("port"), 0, 0, 65535)
    out["connections"] = _int(o.get("connections"), 500, 10, 5000)
    for k in ("upnp", "dht", "pex", "lsd"):
        if isinstance(o.get(k), bool):
            out[k] = o[k]
    enc = o.get("encryption")
    out["encryption"] = enc if enc in ("enabled", "forced", "disabled") else "enabled"
    if isinstance(o.get("sequential"), bool):
        out["sequential"] = o["sequential"]
    return out


def alert_mask(lt, loopback: bool) -> int:
    c = lt.alert.category_t
    mask = (c.error_notification | c.status_notification | c.storage_notification | c.performance_warning
            | c.tracker_notification | c.peer_notification)
    if loopback:
        mask |= c.connect_notification | c.ip_block_notification      # (for the address audit)
    return int(mask)


def settings_for(lt, opts: Mapping, loopback: bool) -> dict:
    """The settings pack of a session with the options ``opts`` (:func:`options`); ``loopback``: its interfaces are
    127.0.0.1 (the switch, the selftest, the tests' seeders)."""
    o = options(opts)
    enc = {"enabled": lt.enc_policy.pe_enabled, "forced": lt.enc_policy.pe_forced,
           "disabled": lt.enc_policy.pe_disabled}[o["encryption"]]
    host = LOOPBACK_HOST if loopback else "0.0.0.0"
    return {
        "listen_interfaces": f"{host}:{o['port']}",
        "outgoing_interfaces": LOOPBACK_HOST if loopback else "",
        "enable_dht": o["dht"], "enable_lsd": o["lsd"], "enable_upnp": o["upnp"], "enable_natpmp": o["upnp"],
        "dht_bootstrap_nodes": ",".join(BOOTSTRAP_NODES) if o["dht"] else "",
        "upload_rate_limit": o["up_kb"] * 1024, "download_rate_limit": o["down_kb"] * 1024,
        "rate_limit_ip_overhead": False, "ignore_limits_on_local_network": False,
        "connections_limit": o["connections"], "max_out_request_queue": REQUEST_QUEUE,
        "max_queued_disk_bytes": DISK_QUEUE, "hashing_threads": 2,
        "out_enc_policy": enc, "in_enc_policy": enc, "allowed_enc_level": lt.enc_level.pe_both, "prefer_rc4": False,
        "proxy_type": lt.proxy_type_t.none, "force_proxy": False, "anonymous_mode": False,
        "max_metadata_size": MAX_METADATA, "stop_tracker_timeout": 1, "alert_queue_size": 5000,
        # outgoing connections over TCP (incoming uTP is still taken): libtorrent 2.0.15 tries uTP first, and its uTP
        # moved 10 MB/s where TCP moved 117 MB/s from the same 16 capped seeders (measured on this machine)
        "enable_outgoing_utp": False,
        "alert_mask": alert_mask(lt, loopback),
        # every peer of a loopback swarm is 127.0.0.1
        "allow_multiple_connections_per_ip": bool(loopback),
    }


# ====================================================================== the session
def _host_of(value) -> str:
    """The host an alert attribute names: an (ip, port) tuple, a URL, an address string ('' = none)."""
    if value is None:
        return ""
    if isinstance(value, tuple):
        return str(value[0] if value else "").strip("[]").lower()
    s = str(value).strip()
    if "://" in s:
        return endpoint_host(s)
    return s.strip("[]").lower()


_ADDR_ATTRS = ("endpoint", "ip", "local_endpoint", "address", "external_address", "url", "tracker_url")
_UNSPECIFIED = {"", "0.0.0.0", "::", "none"}
# the sessions this process opened (newest last, at most HISTORY): what their alerts named stays readable
HISTORY = 64
opened: list = []


class BtSession:
    """One libtorrent session made by :func:`open_session`.  ``ses`` is the libtorrent session (None once closed),
    ``addresses`` every host an alert named so far, ``loopback`` the mode."""

    def __init__(self, lt, ses, opts: dict, loopback: bool, env: Optional[Mapping[str, str]] = None):
        from ..core.bt_policy import require_bt_available

        require_bt_available()
        self.lt = lt
        self.ses = ses
        self.opts = opts
        self.loopback = loopback
        self.env = env
        self.forced = loopback_forced(env)
        self.addresses: set[str] = set()
        self.violations: list[str] = []
        self.perf: dict[str, int] = {}          # performance alerts so far, by warning name (the task log, the bench)
        self._hints: dict[str, float] = {}
        self._network_events: dict[str, dict] = {}
        self._injected_trackers: set[str] = set()

    # ------------------------------------------------------------ alerts
    def audit(self, alert) -> None:
        """Record the addresses ``alert`` names; in loopback mode one that is not 127.0.0.1 raises LoopbackRefused."""
        for attr in _ADDR_ATTRS:
            try:
                v = getattr(alert, attr, None)
                v = v() if callable(v) else v
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                _log.debug("读取 BT 告警地址属性 %s 失败", attr, exc_info=True)
                continue
            host = _host_of(v)
            if host in _UNSPECIFIED:
                continue
            self.addresses.add(host)
            if self.loopback and host != LOOPBACK_HOST:
                self.violations.append(f"{type(alert).__name__}.{attr}={host}")
        if self.loopback and self.violations:
            raise LoopbackRefused(f"BT 会话被拒绝：{LOOPBACK_ENV} loopback session saw {self.violations[:3]!r}")

    def alerts(self) -> list:
        """The alerts that came in, each audited (:meth:`audit`) and fed to the hints."""
        if self.ses is None:
            return []
        out = self.ses.pop_alerts()
        for a in out:
            self.audit(a)
            self._network_alert(a)
            if isinstance(a, self.lt.performance_alert):
                self._perf(a)
        return out

    def _network_alert(self, alert) -> None:
        """Keep only bounded categories and numbers: native messages/URLs can contain tracker passkeys."""
        kind = {"listen_failed_alert": "listen", "tracker_error_alert": "tracker",
                "tracker_warning_alert": "tracker_warning", "udp_error_alert": "udp"}.get(type(alert).__name__)
        if kind is None:
            return
        event = {"count": self._network_events.get(kind, {}).get("count", 0) + 1}
        self._network_events[kind] = event
        try:
            err_obj = getattr(alert, "error", None)
            if err_obj is not None:
                code = err_obj.value()
                if type(code) is int:
                    event["code"] = code
        except (AttributeError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT 告警错误码失败", exc_info=True)
        try:
            status = getattr(alert, "status_code", None)
            if type(status) is int and 100 <= status <= 599:
                event["http"] = status
        except (AttributeError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT 告警 HTTP 状态码失败", exc_info=True)

    def discovery_status(self) -> dict:
        """Native observations, with None for unavailable evidence (never guessed as zero)."""
        out = dict(dht_nodes=None, dht_running=None, listening=None, listen_port=None, paused=None,
                   bootstrap_nodes=None, errors={key: dict(value) for key, value in self._network_events.items()})
        ses = self.ses
        if ses is None:
            return out
        for key, method in (("dht_running", "is_dht_running"), ("listening", "is_listening"),
                            ("paused", "is_paused")):
            try:
                value = getattr(ses, method)()
                if type(value) is bool:
                    out[key] = value
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                _log.debug("读取 BT 会话状态 %s 失败", method, exc_info=True)
        try:
            value = ses.listen_port()
            if type(value) is int and 0 <= value <= 65535:
                out["listen_port"] = value
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT 监听端口失败", exc_info=True)
        try:
            value = ses.status().dht_nodes
            if type(value) is int and value >= 0:
                out["dht_nodes"] = value
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT DHT 节点数失败", exc_info=True)
        try:
            value = ses.get_settings().get("dht_bootstrap_nodes")
            if isinstance(value, str):
                out["bootstrap_nodes"] = len([node for node in value.split(",") if node.strip()])
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT DHT 引导节点配置失败", exc_info=True)
        return out

    def wait(self, ms: int) -> None:
        if self.ses is not None:
            self.ses.wait_for_alert(int(ms))

    def peer_log(self, on: bool) -> None:
        """The peer log alerts on or off (on only while a magnet waits for its metadata: libtorrent tells a metadata
        size above ``max_metadata_size`` there and nowhere else; at full speed they would flood the queue)."""
        if self.ses is None:
            return
        mask = alert_mask(self.lt, self.loopback)
        if on:
            mask |= int(self.lt.alert.category_t.peer_log_notification)
        try:
            self.ses.apply_settings({"alert_mask": int(mask)})
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("切换 BT peer_log 告警掩码失败", exc_info=True)

    def add_torrent(self, atp):
        """``ses.add_torrent(atp)`` once the loopback rule (:func:`check_endpoints`) saw everything the torrent would
        contact, as libtorrent read it (:func:`torrent_endpoints`: the magnet, its resume data, its .torrent).
        v0.44: the public-tracker append and the ``sequential`` flag are applied first, so the rule sees them too."""
        from ..core.bt_policy import require_bt_available

        require_bt_available()
        self._extra_trackers(atp)
        self._sequential_flag(atp)
        check_endpoints(torrent_endpoints(atp), self.env)
        return self.ses.add_torrent(atp)

    def _extra_trackers(self, atp) -> None:
        """Append :data:`PUBLIC_TRACKERS` (deduplicated against the torrent's own trackers, also its .torrent's
        announce-list) when ``Settings.bt_extra_trackers`` is on.  Never in loopback mode (the rule refuses any
        non-127.0.0.1 endpoint), never for a private torrent (its own trackers only); a settings read failure keeps
        the old behaviour (nothing appended)."""
        if self.loopback:
            return
        ti = getattr(atp, "ti", None)
        if ti is not None and ti.priv():
            return
        try:
            from ..core.settings import Settings

            extra = bool(Settings.load().bt_extra_trackers)
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 bt_extra_trackers 配置失败，保持默认行为", exc_info=True)
            extra = False
        if not extra:
            return
        merged = [str(t) for t in getattr(atp, "trackers", None) or ()]
        have = set(merged)
        if ti is not None:
            have.update(str(a.url) for a in ti.trackers())
        injected = []
        for t in PUBLIC_TRACKERS:
            if t not in have:
                have.add(t)
                merged.append(t)
                injected.append(t)
        atp.trackers = merged
        if injected:
            self._injected_trackers.update(injected)

    @staticmethod
    def _tracker_url(entry) -> str:
        if isinstance(entry, Mapping):
            return str(entry.get("url", ""))
        return str(getattr(entry, "url", entry))

    def strip_injected_trackers(self, handle, ti=None, own_trackers: Iterable[str] = ()) -> int:
        """Strip :data:`PUBLIC_TRACKERS` injected before metadata arrived (e.g. when a magnet resolves to a private
        torrent) so a private torrent never keeps announcing to public trackers."""
        if handle is None:
            return 0
        own = {str(t) for t in own_trackers or ()}
        if ti is not None:
            try:
                own.update(self._tracker_url(a) for a in ti.trackers())
            except (AttributeError, KeyError, RuntimeError, TypeError, ValueError):
                _log.debug("读取种子原始 tracker 列表失败", exc_info=True)
        to_strip = (set(self._injected_trackers) | set(PUBLIC_TRACKERS)) - own
        if not to_strip:
            return 0
        try:
            current = list(handle.trackers())
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("读取 BT 句柄 tracker 列表失败", exc_info=True)
            return 0
        kept = [entry for entry in current if self._tracker_url(entry) not in to_strip]
        removed = len(current) - len(kept)
        if removed > 0:
            handle.replace_trackers(kept)
        return removed

    def _sequential_flag(self, atp) -> None:
        """An explicit bool ``opts['sequential']`` sets / clears ``torrent_flags.sequential_download``; a missing
        key keeps whatever the resume data carried (the old behaviour)."""
        seq = self.opts.get("sequential")
        if not isinstance(seq, bool):
            return
        bit = int(self.lt.torrent_flags.sequential_download)
        flags = int(atp.flags)
        atp.flags = (flags | bit) if seq else (flags & ~bit)

    # ------------------------------------------------------------ hints
    def _perf(self, alert) -> None:
        code = int(getattr(alert, "warning_code", -1))
        w = self.lt.performance_warning_t
        name = next((k for k, v in w.names.items() if int(v) == code), str(code))
        self.perf[name] = self.perf.get(name, 0) + 1
        if code in (int(w.outstanding_disk_buffer_limit_reached), int(w.too_high_disk_queue_limit)):
            self.flag(HINT_DISK)
        elif code == int(w.too_few_file_descriptors):
            self.flag(HINT_CONNECTIONS)

    def flag(self, hint: str) -> None:
        self._hints[hint] = time.monotonic()

    def hint(self) -> str:
        """The bottleneck to show now ('' = none): no peers, then the disk, the upload cap, the connection limit."""
        now = time.monotonic()
        for h in (HINT_NO_PEERS, HINT_DISK, HINT_UPLOAD, HINT_CONNECTIONS):
            if now - self._hints.get(h, -1e9) <= HINT_HOLD:
                return h
        return ""

    @staticmethod
    def capped_upload(status) -> float:
        """Bytes/s of what the upload cap holds: payload and protocol messages.  ``upload_rate`` also counts
        libtorrent's estimate of the TCP/IP overhead, which the cap leaves out (``rate_limit_ip_overhead`` off): about
        2.8 % of a download, so more than a 1 MB/s cap from about 36 MB/s on, while peers wait a tick for their
        requests' share anyway.  libtorrent books the same estimate on the download side, where it is
        ``download_rate`` less the payload and the header of every block (measured at 58 MB/s: 1642 KB/s each way,
        against 66 KB/s of capped protocol)."""
        def rate(name: str) -> float:
            return float(getattr(status, name, 0) or 0)

        got = rate("download_payload_rate")
        overhead = max(0.0, rate("download_rate") - got * (1 + BLOCK_HEADER / BLOCK))
        return max(rate("upload_payload_rate"), rate("upload_rate") - overhead)

    def check_peers(self, handle, status) -> None:
        """Look at the peers of ``handle`` (every few seconds): our upload cap holds back the requests to the peers we
        download from -> the upload hint; downloads that wait for the disk -> the disk hint; the connection limit."""
        if self.ses is None or handle is None:
            return
        try:
            if int(status.num_connections) >= 0.95 * self.opts["connections"]:
                self.flag(HINT_CONNECTIONS)
            if not self.opts["up_kb"] and not status.download_payload_rate:
                return
            peers = handle.get_peer_info()
        except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("检查 BT 节点状态提示失败", exc_info=True)
            return
        pi = self.lt.peer_info
        feeding = [p for p in peers if p.payload_down_speed > 0]
        if not feeding:
            return
        capped = sum(1 for p in feeding if int(p.write_state) & int(pi.bw_limit))
        disk = sum(1 for p in feeding if int(p.read_state) & int(pi.bw_disk))
        if self.opts["up_kb"] and capped * 2 >= len(feeding) \
                and self.capped_upload(status) >= 0.9 * self.opts["up_kb"] * 1024:
            self.flag(HINT_UPLOAD)
        if disk * 2 >= len(feeding):
            self.flag(HINT_DISK)

    # ------------------------------------------------------------ DHT nodes
    def save_dht_nodes(self) -> int:
        """Keep the DHT's nodes (never its node id) in ``bt\\dht_nodes.dat``, written atomically; the number kept.
        Nothing in loopback mode or without DHT."""
        if self.ses is None or self.loopback or not self.opts.get("dht"):
            return 0
        try:
            state = self.ses.save_state(int(self.lt.save_state_flags_t.save_dht_state))
        except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
            _log.debug("导出 BT DHT 状态失败", exc_info=True)
            return 0
        nodes = dht_nodes_of(state)
        if nodes:
            try:
                write_dht_nodes(nodes)
            except (OSError, ValueError, TypeError):
                _log.debug("写入 BT DHT 节点文件失败", exc_info=True)
                return 0
        return len(nodes)

    def load_dht_nodes(self) -> int:
        """Add the saved DHT nodes to this session's routing table (pinged by libtorrent); nothing in loopback mode
        or without DHT."""
        if self.ses is None or self.loopback or not self.opts.get("dht"):
            return 0
        n = 0
        for host, port in read_dht_nodes():
            try:
                self.ses.add_dht_node((host, port))
                n += 1
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                _log.debug("恢复 BT DHT 节点失败: %s:%s", host, port, exc_info=True)
                continue
        return n

    # ------------------------------------------------------------ the end
    def close(self) -> None:
        """Tear the session down (idempotent): its DHT nodes saved, paused, then the libtorrent session object
        released - its destructor waits for libtorrent's threads (a tracker goodbye at most ``stop_tracker_timeout``).
        A ``--worker`` leaves through ``os._exit`` after ``done``, so this must run inside the engine's ``run``."""
        ses = self.ses
        if ses is None:
            return
        try:
            try:
                self.save_dht_nodes()
            except (AttributeError, KeyError, OSError, RuntimeError, TypeError, ValueError):
                _log.debug("关闭 BT 会话前保存 DHT 节点失败", exc_info=True)
            try:
                ses.pause()
            except (AttributeError, OSError, RuntimeError, TypeError, ValueError):
                _log.debug("关闭 BT 会话前暂停会话失败", exc_info=True)
        finally:
            self.ses = None
            del ses                                 # (the last reference: libtorrent's destructor runs here)


def dht_nodes_of(state) -> list[tuple[str, int]]:
    """The IPv4 nodes in a ``session.save_state`` entry (``{'dht state': {'nodes': [compact 6 bytes, …]}}``; the node
    ids in it are dropped)."""
    def get(d, key):
        if not isinstance(d, dict):
            return None
        return d.get(key) if key in d else d.get(key.encode() if isinstance(key, str) else key)

    dht = get(state, "dht state")
    raw = get(dht, "nodes")
    if isinstance(raw, (bytes, bytearray)):
        raw = [bytes(raw[i:i + 6]) for i in range(0, len(raw) - len(raw) % 6, 6)]
    out: list[tuple[str, int]] = []
    for item in raw if isinstance(raw, list) else []:
        if isinstance(item, str):
            item = item.encode("latin-1", "replace")
        if isinstance(item, (bytes, bytearray)) and len(item) == 6:
            host = socket.inet_ntoa(bytes(item[:4]))
            port = int.from_bytes(bytes(item[4:6]), "big")
            if port and (host, port) not in out:
                out.append((host, port))
    return out[:DHT_NODES_MAX]


def write_dht_nodes(nodes: Iterable[tuple[str, int]]) -> None:
    """``bt\\dht_nodes.dat``: {"nodes": ["ip:port", …]} (nodes only, never a node id), written atomically."""
    from ..core import torrent_meta as TM
    from ..core.settings import atomic_write_text

    keep = [f"{h}:{int(p)}" for h, p in list(nodes)[:DHT_NODES_MAX]]
    atomic_write_text(TM.dht_nodes_path(), json.dumps({"nodes": keep}))


def read_dht_nodes() -> list[tuple[str, int]]:
    """The saved DHT nodes ([] when none or broken)."""
    from ..core import torrent_meta as TM

    try:
        p = TM._app_bt() / TM.DHT_NODES_FILE                        # (reading creates nothing)
        d = json.loads(p.read_text("utf-8")) if p.is_file() else {}
    except (OSError, ValueError):
        return []
    out = []
    for s in d.get("nodes", []) if isinstance(d, dict) else []:
        host, _, port = str(s).rpartition(":")
        try:
            socket.inet_aton(host)
            if host.count(".") == 3 and 0 < int(port) < 65536:
                out.append((host, int(port)))
        except (OSError, ValueError):
            continue
    return out[:DHT_NODES_MAX]


def _ip_filter(lt, loopback: bool):
    """IPv6 is never used; in loopback mode nothing but 127.0.0.1 either."""
    f = lt.ip_filter()
    f.add_rule("::", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", 1)
    if loopback:
        f.add_rule("0.0.0.0", "255.255.255.255", 1)
        f.add_rule(LOOPBACK_HOST, LOOPBACK_HOST, 0)
    return f


def open_session(opts: Optional[Mapping] = None, *, loopback: Optional[bool] = None, endpoints: Iterable[str] = (),
                 extra: Optional[Mapping] = None, env: Optional[Mapping[str, str]] = None) -> BtSession:
    """A new libtorrent session for the options ``opts`` (``TaskOptions.bt``-like, :func:`options`).

    ``loopback``: its interfaces are 127.0.0.1 - None = the ``OG_BT_LOOPBACK`` switch decides (the engine), True for
    sessions that are loopback-only by design (``bt_selftest``, the tests' seeders); ``endpoints``: the trackers, web
    seeds and peers it will be given (checked by the loopback rule); ``extra``: settings over the computed pack (tests
    and the bench: a seeder's upload cap ...).  :func:`check_session` runs on the final settings first:
    :class:`LoopbackRefused` when the rule refuses it; a PermanentError when libtorrent is missing."""
    env = os.environ if env is None else env
    from ..core.bt_policy import require_bt_available

    require_bt_available()
    forced = loopback_forced(env)
    mode = forced if loopback is None else (bool(loopback) or forced)
    lt = libtorrent()
    o = options(opts)
    pack = settings_for(lt, o, mode)
    pack.update(dict(extra or {}))
    from .bandwidth_runtime import active_budget
    budget = active_budget()
    if budget is not None:
        # A BT worker owns exactly one libtorrent session; fail closed for future multi-session paths.
        if getattr(budget, "bt_session_claimed", False):
            from ..core.errors import UnsupportedError
            raise UnsupportedError("有限总媒体预算下不能在同一任务启动第二个BT会话")
        budget.bt_session_claimed = True
        old_cap = int(pack.get("download_rate_limit") or 0)
        pack["download_rate_limit"] = min(old_cap, budget.rate) if old_cap > 0 else budget.rate
        pack["ignore_limits_on_local_network"] = False
    eps = [str(e) for e in endpoints or () if str(e).strip()]
    # (a proxy or an I2P router named in ``extra`` is a host the session would contact as well)
    if int(pack.get("proxy_type") or 0) != int(lt.proxy_type_t.none):
        eps.append(f"{pack.get('proxy_hostname') or ''}:{pack.get('proxy_port') or 0}")
    if str(pack.get("i2p_hostname") or "").strip():
        eps.append(f"{pack['i2p_hostname']}:{pack.get('i2p_port') or 0}")
    bootstrap = [n for n in str(pack.get("dht_bootstrap_nodes") or "").split(",") if n.strip()]
    for listen in str(pack.get("listen_interfaces") or "").split(",") or [""]:
        check_session(listen=listen, outgoing=str(pack.get("outgoing_interfaces") or ""),
                      dht=bool(pack.get("enable_dht")), lsd=bool(pack.get("enable_lsd")),
                      upnp=bool(pack.get("enable_upnp")), natpmp=bool(pack.get("enable_natpmp")),
                      bootstrap=bootstrap, endpoints=eps, env=env)
    ses = lt.session(pack)
    session = BtSession(lt, ses, o, mode, env)
    opened.append(session)
    del opened[:-HISTORY]
    try:
        session.budget_download_bps = int(ses.get_settings()["download_rate_limit"]) if budget is not None else 0
        ses.set_ip_filter(_ip_filter(lt, mode))
        session.load_dht_nodes()
    except BaseException:
        session.close()
        raise
    return session
