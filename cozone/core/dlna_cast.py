"""Pure-stdlib DLNA / UPnP AVTransport discovery and LAN-only living-room TV casting."""
from __future__ import annotations

from dataclasses import dataclass
import ipaddress
import os
import socket
import threading
import time
import urllib.error
from urllib.parse import urljoin, urlsplit
import urllib.request
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as _xml_escape

SSDP_ADDR = "239.255.255.250"
SSDP_PORT = 1900
AVTRANSPORT_SERVICE_TYPE = "urn:schemas-upnp-org:service:AVTransport:1"
DEFAULT_DISCOVERY_TIMEOUT = 2.0
MAX_DISCOVERY_TIMEOUT = 5.0
MAX_DESCRIPTION_BYTES = 256 * 1024


class DlnaCastError(RuntimeError):
    """Raised when DLNA validation, discovery, or SOAP transport fails."""


@dataclass(frozen=True)
class DlnaDevice:
    friendly_name: str
    location: str
    control_url: str
    udn: str = ""
    manufacturer: str = ""
    model_name: str = ""
    host: str = ""
    service_type: str = AVTRANSPORT_SERVICE_TYPE


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise DlnaCastError(f"DLNA 请求禁止重定向 ({code})")


_NO_REDIRECT_OPENER: urllib.request.OpenerDirector | None = None
_NO_REDIRECT_OPENER_LOCK = threading.Lock()


def _get_no_redirect_opener() -> urllib.request.OpenerDirector:
    """Lazy-initialize the shared no-redirect URL opener on first DLNA network use."""
    global _NO_REDIRECT_OPENER
    opener = _NO_REDIRECT_OPENER
    if opener is None:
        with _NO_REDIRECT_OPENER_LOCK:
            opener = _NO_REDIRECT_OPENER
            if opener is None:
                opener = urllib.request.build_opener(_NoRedirectHandler())
                _NO_REDIRECT_OPENER = opener
    return opener


def is_private_lan_ip(host: str) -> bool:
    """Return True strictly for RFC1918 IPv4 or ULA IPv6 private LAN literal addresses."""
    raw = str(host or "").strip().strip("[]")
    if not raw or "%" in raw:
        return False
    try:
        ip = ipaddress.ip_address(raw)
    except ValueError:
        return False
    return bool(
        ip.is_private
        and not ip.is_loopback
        and not ip.is_link_local
        and not ip.is_multicast
        and not ip.is_unspecified
        and not ip.is_reserved
    )


def validate_lan_control_url(url: str) -> str:
    """Validate that a DLNA LOCATION or SOAP controlURL targets a strict LAN-only private IP."""
    cleaned = str(url or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise DlnaCastError("无效的 DLNA 控制地址")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https"):
        raise DlnaCastError(f"DLNA 控制地址仅允许 HTTP/HTTPS: {parsed.scheme!r}")
    if parsed.username or parsed.password:
        raise DlnaCastError("DLNA 控制地址不允许包含凭据")
    host = parsed.hostname or ""
    if not is_private_lan_ip(host):
        raise DlnaCastError(f"拒绝向非局域网私有 IP 发送 DLNA 控制请求: {host!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise DlnaCastError("DLNA 控制地址端口无效") from exc
    if port is not None and not (1 <= port <= 65535):
        raise DlnaCastError("DLNA 控制地址端口越界")
    return cleaned


def validate_media_url(media_url: str) -> str:
    """Validate a media URL to be cast to a DLNA renderer."""
    cleaned = str(media_url or "").strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise DlnaCastError("无效的投屏媒体地址")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.hostname:
        raise DlnaCastError("投屏媒体地址必须为有效的 HTTP/HTTPS URL")
    return cleaned


def parse_ssdp_response(raw: bytes | str) -> dict[str, str]:
    """Parse an SSDP M-SEARCH UDP response into lowercased header key/value pairs."""
    text = raw.decode("utf-8", errors="ignore") if isinstance(raw, (bytes, bytearray)) else str(raw or "")
    lines = text.splitlines()
    if not lines:
        return {}
    headers: dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        if key:
            headers[key] = v.strip()
    return headers


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


def parse_device_description(xml_text: str | bytes, location: str) -> DlnaDevice | None:
    """Parse UPnP device description XML and extract AVTransport controlURL."""
    safe_loc = validate_lan_control_url(location)
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    friendly_name = ""
    udn = ""
    manufacturer = ""
    model_name = ""
    control_url = ""

    for el in root.iter():
        tag = _local_tag(el.tag)
        txt = (el.text or "").strip()
        if tag == "friendlyName" and not friendly_name and txt:
            friendly_name = txt
        elif tag == "UDN" and not udn and txt:
            udn = txt
        elif tag == "manufacturer" and not manufacturer and txt:
            manufacturer = txt
        elif tag == "modelName" and not model_name and txt:
            model_name = txt
        elif tag == "service":
            svc_type = ""
            svc_ctrl = ""
            for child in el:
                ctag = _local_tag(child.tag)
                ctext = (child.text or "").strip()
                if ctag == "serviceType":
                    svc_type = ctext
                elif ctag == "controlURL":
                    svc_ctrl = ctext
            if svc_type == AVTRANSPORT_SERVICE_TYPE and svc_ctrl:
                control_url = urljoin(safe_loc, svc_ctrl)

    if not control_url:
        return None
    try:
        safe_ctrl = validate_lan_control_url(control_url)
    except DlnaCastError:
        return None
    host = urlsplit(safe_ctrl).hostname or ""
    return DlnaDevice(
        friendly_name=friendly_name or f"DLNA TV ({host})",
        location=safe_loc,
        control_url=safe_ctrl,
        udn=udn,
        manufacturer=manufacturer,
        model_name=model_name,
        host=host,
        service_type=AVTRANSPORT_SERVICE_TYPE,
    )


def _fetch_device_description(location: str, *, timeout: float = 1.5) -> DlnaDevice | None:
    safe_loc = validate_lan_control_url(location)
    req = urllib.request.Request(safe_loc, headers={"User-Agent": "COZONE-DLNA/1.0"})
    try:
        with _get_no_redirect_opener().open(req, timeout=max(0.2, float(timeout))) as resp:
            raw = resp.read(MAX_DESCRIPTION_BYTES)
    except (urllib.error.URLError, OSError, DlnaCastError):
        return None
    return parse_device_description(raw, safe_loc)


def discover_dlna_devices(
    timeout: float = DEFAULT_DISCOVERY_TIMEOUT,
    *,
    allow_in_tests: bool = False,
) -> list[DlnaDevice]:
    """Discover LAN DLNA renderers supporting AVTransport:1 via UDP SSDP M-SEARCH.

    Returns ``[]`` with zero socket calls when ``PYTEST_CURRENT_TEST`` is set unless
    ``allow_in_tests=True``.
    """
    if os.environ.get("PYTEST_CURRENT_TEST") and not allow_in_tests:
        return []

    bounded = max(0.1, min(float(timeout), MAX_DISCOVERY_TIMEOUT))
    mx = max(1, min(2, int(bounded)))
    msearch = (
        "M-SEARCH * HTTP/1.1\r\n"
        f"HOST: {SSDP_ADDR}:{SSDP_PORT}\r\n"
        'MAN: "ssdp:discover"\r\n'
        f"MX: {mx}\r\n"
        f"ST: {AVTRANSPORT_SERVICE_TYPE}\r\n"
        "\r\n"
    ).encode("ascii")

    locations: list[str] = []
    seen_locs: set[str] = set()
    deadline = time.monotonic() + bounded

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, 2)
        except OSError:
            pass
        sock.settimeout(min(0.4, bounded))
        sock.sendto(msearch, (SSDP_ADDR, SSDP_PORT))
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                break
            sock.settimeout(min(0.4, rem))
            try:
                data, _addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            hdrs = parse_ssdp_response(data)
            loc = hdrs.get("location", "").strip()
            if not loc or loc in seen_locs:
                continue
            try:
                safe_loc = validate_lan_control_url(loc)
            except DlnaCastError:
                continue
            seen_locs.add(safe_loc)
            locations.append(safe_loc)
    except OSError:
        return []
    finally:
        try:
            sock.close()
        except OSError:
            pass

    devices: list[DlnaDevice] = []
    seen_ctrl: set[str] = set()
    for loc in locations:
        rem = deadline - time.monotonic()
        fetch_timeout = max(0.4, min(1.5, rem if rem > 0 else 0.8))
        dev = _fetch_device_description(loc, timeout=fetch_timeout)
        if dev is not None and dev.control_url not in seen_ctrl:
            seen_ctrl.add(dev.control_url)
            devices.append(dev)
    return devices


def build_didl_metadata(media_url: str, title: str = "") -> str:
    """Build minimal DIDL-Lite metadata XML for SetAVTransportURI."""
    safe_title = _xml_escape(str(title or "媒体播放").strip()[:200])
    safe_url = _xml_escape(media_url)
    return (
        '<DIDL-Lite xmlns="urn:schemas-upnp-org:metadata-1-0/DIDL-Lite/" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:upnp="urn:schemas-upnp-org:metadata-1-0/upnp/">'
        '<item id="0" parentID="-1" restricted="1">'
        f"<dc:title>{safe_title}</dc:title>"
        "<upnp:class>object.item.videoItem</upnp:class>"
        f'<res protocolInfo="http-get:*:video/*:*">{safe_url}</res>'
        "</item></DIDL-Lite>"
    )


def build_soap_envelope(action: str, params: dict[str, str], *, service_type: str = AVTRANSPORT_SERVICE_TYPE) -> bytes:
    """Build a UTF-8 SOAP 1.1 envelope for a UPnP AVTransport action."""
    body_parts = "".join(f"<{k}>{_xml_escape(str(v))}</{k}>" for k, v in params.items())
    xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
        's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/">'
        "<s:Body>"
        f'<u:{action} xmlns:u="{service_type}">'
        f"{body_parts}"
        f"</u:{action}>"
        "</s:Body>"
        "</s:Envelope>"
    )
    return xml.encode("utf-8")


def _send_soap_action(
    device: DlnaDevice,
    action: str,
    params: dict[str, str],
    *,
    timeout: float = 5.0,
) -> tuple[int, str]:
    ctrl_url = validate_lan_control_url(device.control_url)
    svc_type = device.service_type or AVTRANSPORT_SERVICE_TYPE
    payload = build_soap_envelope(action, params, service_type=svc_type)
    req = urllib.request.Request(
        ctrl_url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": 'text/xml; charset="utf-8"',
            "SOAPACTION": f'"{svc_type}#{action}"',
            "Connection": "close",
        },
    )
    try:
        with _get_no_redirect_opener().open(req, timeout=max(0.5, float(timeout))) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            body = resp.read(65536).decode("utf-8", errors="ignore")
            return status, body
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read(4096).decode("utf-8", errors="ignore")
        except Exception:
            pass
        raise DlnaCastError(f"DLNA {action} HTTP {exc.code}: {err_body[:200]}") from exc
    except (urllib.error.URLError, OSError) as exc:
        raise DlnaCastError(f"DLNA {action} 连接失败: {exc}") from exc


def cast_media_url(
    device: DlnaDevice,
    media_url: str,
    title: str = "",
    *,
    timeout: float = 5.0,
) -> dict:
    """Send SetAVTransportURI + Play SOAP commands to cast ``media_url`` to a LAN DLNA TV."""
    ctrl_url = validate_lan_control_url(device.control_url)
    safe_media = validate_media_url(media_url)
    didl = build_didl_metadata(safe_media, title=title)
    _send_soap_action(
        device,
        "SetAVTransportURI",
        {
            "InstanceID": "0",
            "CurrentURI": safe_media,
            "CurrentURIMetaData": didl,
        },
        timeout=timeout,
    )
    _send_soap_action(
        device,
        "Play",
        {
            "InstanceID": "0",
            "Speed": "1",
        },
        timeout=timeout,
    )
    return {
        "ok": True,
        "device": device.friendly_name,
        "control_url": ctrl_url,
        "media_url": safe_media,
        "title": title,
    }


def stop_cast(device: DlnaDevice, *, timeout: float = 5.0) -> dict:
    """Send SOAP Stop command to halt playback on a LAN DLNA renderer."""
    ctrl_url = validate_lan_control_url(device.control_url)
    _send_soap_action(
        device,
        "Stop",
        {"InstanceID": "0"},
        timeout=timeout,
    )
    return {
        "ok": True,
        "device": device.friendly_name,
        "control_url": ctrl_url,
    }
