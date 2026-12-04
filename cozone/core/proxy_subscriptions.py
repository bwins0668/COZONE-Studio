"""Bounded Clash/URI subscription parsing; never execute imported configuration."""
from __future__ import annotations

import base64
from dataclasses import dataclass, field
import hashlib
import ipaddress
import json
import re
from urllib.parse import urlsplit, unquote, parse_qsl
import uuid

MAX_BYTES = 1024 * 1024
MAX_NODES = 256
MAX_DEPTH = 16
MAX_TOKENS = 60000


class ProxySubscriptionError(ValueError):
    """Errors contain no parser excerpts, input values, URLs or credentials."""


def _text(value, maximum=2048, *, empty=False):
    if not isinstance(value, str) or (not value and not empty) or len(value) > maximum or any(ord(c) < 32 for c in value):
        raise ProxySubscriptionError("节点文本字段无效")
    return value


def _integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ProxySubscriptionError("节点数值字段无效")


def _host(value):
    value = _text(value, 253)
    if any(c in value for c in "/\\@?#% "):
        raise ProxySubscriptionError("节点服务器必须是主机名或 IP 地址")
    try:
        ipaddress.ip_address(value)
    except ValueError:
        try:
            encoded = value.encode("idna").decode("ascii")
            if not all(part and len(part) <= 63 and all(c.isalnum() or c == '-' for c in part)
                       and not part.startswith('-') and not part.endswith('-') for part in encoded.rstrip('.').split('.')):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ProxySubscriptionError("节点服务器格式无效") from None
    return value


def _keys(value, allowed):
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise ProxySubscriptionError("节点参数必须是字段对象")
    if set(value) - set(allowed):
        raise ProxySubscriptionError("节点含未知参数；插件、任意文件、脚本或拨号链不会导入")


@dataclass(frozen=True)
class ProxyNode:
    name: str
    protocol: str
    _payload: str = field(repr=False)
    id: str = ""

    def __repr__(self):
        return f"ProxyNode(protocol={self.protocol!r}, id={self.id!r})"

    def core_proxy(self) -> dict:
        value = json.loads(self._payload)
        value["name"] = "og-selected"
        value["udp"] = False  # disable application UDP forwarding, not QUIC's own transport
        return value

    def record(self) -> dict:
        """Sensitive representation: only for generated core config / DPAPI storage."""
        return json.loads(self._payload)


_COMMON = {"name", "type", "server", "port", "udp", "tfo", "client-fingerprint"}
_TLS = {"sni", "servername", "skip-cert-verify", "alpn"}
_TRANSPORT = {"network", "ws-opts", "grpc-opts"}
_FIELDS = {
    "ss": {"cipher", "password"},
    "trojan": {"password"} | _TLS | _TRANSPORT,
    "vmess": {"uuid", "alterId", "cipher", "tls"} | _TLS | _TRANSPORT,
    "vless": {"uuid", "tls", "flow", "reality-opts"} | _TLS | _TRANSPORT,
    "http": {"username", "password", "tls"} | _TLS,
    "socks5": {"username", "password", "tls"} | _TLS,
    "hysteria2": {"password", "obfs", "obfs-password", "up", "down"} | _TLS,
    "tuic": {"uuid", "password", "congestion-controller", "udp-relay-mode", "disable-sni",
             "reduce-rtt", "heartbeat-interval", "request-timeout", "max-udp-relay-packet-size"} | _TLS,
}
_SS_CIPHERS = {"aes-128-gcm", "aes-192-gcm", "aes-256-gcm", "chacha20-ietf-poly1305",
               "xchacha20-ietf-poly1305", "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm",
               "2022-blake3-chacha20-poly1305"}
_FINGERPRINTS = {"chrome", "firefox", "safari", "ios", "android", "edge", "360", "qq", "random", "randomized"}


def _validate_transport(value):
    network = value.get("network", "tcp")
    if network not in ("tcp", "ws", "grpc"):
        raise ProxySubscriptionError("不支持此传输类型；当前支持 TCP、WS 和 gRPC")
    if "ws-opts" in value:
        if network != "ws":
            raise ProxySubscriptionError("WS 参数必须配合 WS 传输")
        ws = value["ws-opts"]
        _keys(ws, {"path", "headers", "max-early-data", "early-data-header-name"})
        if "path" in ws:
            _text(ws["path"], 4096)
            if not ws["path"].startswith("/"):
                raise ProxySubscriptionError("WS path 必须是绝对请求路径")
        if "headers" in ws:
            headers = ws["headers"]
            _keys(headers, {"Host", "host", "User-Agent", "user-agent"})
            if "Host" in headers and "host" in headers:
                raise ProxySubscriptionError("WS Host 字段重复")
            for content in headers.values():
                _text(content, 1024)
        if "max-early-data" in ws:
            _integer(ws["max-early-data"], 0, 65536)
        if "early-data-header-name" in ws:
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9-]{0,63}", _text(ws["early-data-header-name"], 64)):
                raise ProxySubscriptionError("WS early-data header 名称无效")
    if "grpc-opts" in value:
        if network != "grpc":
            raise ProxySubscriptionError("gRPC 参数必须配合 gRPC 传输")
        grpc = value["grpc-opts"]
        _keys(grpc, {"grpc-service-name"})
        if "grpc-service-name" in grpc:
            _text(grpc["grpc-service-name"], 1024, empty=True)
    if "reality-opts" in value:
        if value["type"] != "vless" or value.get("tls") is not True:
            raise ProxySubscriptionError("Reality 仅接受启用 TLS 的 VLESS 节点")
        reality = value["reality-opts"]
        _keys(reality, {"public-key", "short-id"})
        public = _text(reality.get("public-key"), 64)
        try:
            if len(_decode64(public)) != 32:
                raise ValueError
        except (ValueError, ProxySubscriptionError):
            raise ProxySubscriptionError("Reality 公钥必须是 32 字节 URL-safe base64") from None
        short = reality.get("short-id", "")
        if not isinstance(short, str) or len(short) > 16 or len(short) % 2 or not re.fullmatch(r"[0-9a-fA-F]*", short):
            raise ProxySubscriptionError("Reality short-id 必须是偶数长度十六进制（最多16位）")
        if not value.get("servername") and not value.get("sni"):
            raise ProxySubscriptionError("Reality 节点须显式声明服务器名称")


def validate_node(value: dict) -> ProxyNode:
    if not isinstance(value, dict):
        raise ProxySubscriptionError("节点必须是字段对象")
    protocol = value.get("type")
    if not isinstance(protocol, str) or protocol not in _FIELDS:
        raise ProxySubscriptionError("不支持此节点协议")
    _keys(value, _COMMON | _FIELDS[protocol])
    value = dict(value)
    if "sni" in value and "servername" in value:
        raise ProxySubscriptionError("节点服务器名称参数重复")
    canonical_sni = "servername" if protocol in ("vmess", "vless") else "sni"
    alias_sni = "sni" if canonical_sni == "servername" else "servername"
    if alias_sni in value:
        value[canonical_sni] = value.pop(alias_sni)
    name = _text(value.get("name"), 128)
    _host(value.get("server"))
    _integer(value.get("port"), 1, 65535)
    for key in ("udp", "tls", "skip-cert-verify", "tfo", "disable-sni", "reduce-rtt"):
        if key in value and type(value[key]) is not bool:
            raise ProxySubscriptionError("节点开关必须是布尔值")
    if value.get("skip-cert-verify", False) or value.get("disable-sni", False):
        raise ProxySubscriptionError("不接受关闭 TLS 证书校验或 SNI 的节点，不会自动降级")
    for key in ("username", "password", "flow", "network", "cipher", "obfs", "obfs-password"):
        if key in value:
            _text(value[key], empty=key in ("username", "flow"))
    for key in ("sni", "servername"):
        if key in value:
            _host(value[key])
    if "alpn" in value:
        alpn = value["alpn"]
        if not isinstance(alpn, list) or not 1 <= len(alpn) <= 8:
            raise ProxySubscriptionError("ALPN 必须是有界文本列表")
        for item in alpn:
            _text(item, 64)
    if "client-fingerprint" in value and _text(value["client-fingerprint"], 32) not in _FINGERPRINTS:
        raise ProxySubscriptionError("不支持此 TLS 客户端指纹")
    if protocol in ("ss", "trojan", "hysteria2", "tuic") and not value.get("password"):
        raise ProxySubscriptionError("节点缺少密码")
    if protocol == "ss" and value.get("cipher") not in _SS_CIPHERS:
        raise ProxySubscriptionError("不支持此 Shadowsocks 加密类型")
    if protocol == "ss" and value["cipher"].startswith("2022-"):
        expected = 16 if value["cipher"] == "2022-blake3-aes-128-gcm" else 32
        keys = value["password"].split(":")
        if not 1 <= len(keys) <= 8:
            raise ProxySubscriptionError("Shadowsocks 2022 密钥数量无效")
        try:
            if any(len(base64.b64decode(key.encode("ascii"), validate=True)) != expected for key in keys):
                raise ValueError
        except (ValueError, UnicodeError):
            raise ProxySubscriptionError("Shadowsocks 2022 密钥须为符合加密类型长度的标准 base64") from None
    if protocol in ("vmess", "vless", "tuic"):
        try:
            if not isinstance(value.get("uuid"), str):
                raise ValueError
            uuid.UUID(value["uuid"])
        except ValueError:
            raise ProxySubscriptionError("节点 UUID 无效") from None
    if protocol == "vmess":
        value.setdefault("alterId", 0)
        value.setdefault("cipher", "auto")
        _integer(value["alterId"], 0, 65535)
        if value.get("cipher", "auto") not in {"auto", "aes-128-gcm", "chacha20-poly1305", "none", "zero"}:
            raise ProxySubscriptionError("VMess 加密类型无效")
    if protocol == "vless" and value.get("flow", "") not in ("", "xtls-rprx-vision"):
        raise ProxySubscriptionError("VLESS flow 无效")
    if protocol in ("trojan", "vmess", "vless"):
        _validate_transport(value)
    if protocol == "hysteria2":
        if value.get("obfs", "") not in ("", "salamander"):
            raise ProxySubscriptionError("不支持此 Hysteria2 混淆方式")
        if bool(value.get("obfs")) != bool(value.get("obfs-password")):
            raise ProxySubscriptionError("Hysteria2 混淆方式与密码必须同时声明")
        for key in ("up", "down"):
            if key in value:
                rate = value[key]
                if type(rate) is int:
                    _integer(rate, 1, 1000000)
                elif not isinstance(rate, str) or not re.fullmatch(r"[0-9]{1,7}(?:\.[0-9]{1,3})?(?: ?[KMG]?bps)?", rate, re.I):
                    raise ProxySubscriptionError("Hysteria2 带宽字段无效")
    if protocol == "tuic":
        if value.get("congestion-controller", "cubic") not in ("cubic", "new_reno", "bbr"):
            raise ProxySubscriptionError("TUIC 拥塞控制参数无效")
        if value.get("udp-relay-mode", "native") not in ("native", "quic"):
            raise ProxySubscriptionError("TUIC UDP relay 参数无效")
        for key in ("heartbeat-interval", "request-timeout"):
            if key in value:
                _integer(value[key], 1, 600000)
        if "max-udp-relay-packet-size" in value:
            _integer(value["max-udp-relay-packet-size"], 1200, 65535)
    if protocol in ("http", "socks5") and bool(value.get("username")) != bool(value.get("password")):
        raise ProxySubscriptionError("代理用户名和密码须同时提供")
    payload = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return ProxyNode(name, protocol, payload, hashlib.sha256(payload.encode()).hexdigest()[:24])


def validate_url(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(ord(c) <= 32 for c in value):
        raise ProxySubscriptionError("订阅地址格式无效")
    from .resource_transport import ResourceFetchError, origin_of

    try:
        url = urlsplit(value)
        if (url.scheme != "https" or not url.hostname or url.username is not None
                or url.password is not None or url.fragment or url.port not in (None, 443)):
            raise ValueError
        # Reuse the transport's complete lexical policy, including empty
        # userinfo, backslashes, DEL and canonical host spelling.
        origin_of(value)
    except (ValueError, ResourceFetchError):
        raise ProxySubscriptionError("订阅仅接受无 URL 用户凭据的有效 HTTPS 地址（443端口）") from None
    return value


def _decode64(value):
    if not isinstance(value, str) or len(value) > MAX_BYTES * 2:
        raise ProxySubscriptionError("base64 字段超过安全上限")
    try:
        raw = value.encode("ascii")
        raw += b"=" * (-len(raw) % 4)
        result = base64.b64decode(raw, altchars=b"-_", validate=True)
        if len(result) > MAX_BYTES:
            raise ValueError
        return result
    except (ValueError, UnicodeError):
        raise ProxySubscriptionError("base64 订阅或节点字段无效") from None


def _json_unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ProxySubscriptionError("订阅禁止重复键")
        value[key] = item
    return value


def _uri_integer(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,5}", value):
        raise ProxySubscriptionError("URI 数值字段无效")
    return int(value)


def _uri_node(line, ordinal):
    if len(line) > 16384 or any(ord(c) < 32 for c in line):
        raise ProxySubscriptionError("URI 节点过长或含控制字符")
    try:
        if line.startswith("vmess://"):
            raw = _decode64(line[8:]).decode("utf-8")
            if len(raw) > 16384:
                raise ProxySubscriptionError("VMess URI 对象过大")
            value = json.loads(raw, object_pairs_hook=_json_unique)
            _keys(value, {"v", "ps", "add", "port", "id", "aid", "scy", "net", "type", "host", "path", "tls", "sni", "alpn", "fp"})
            if value.get("type", "none") not in ("none", ""):
                raise ProxySubscriptionError("不支持 VMess URI 的头部伪装")
            node = {"name": value.get("ps") or f"导入节点 {ordinal}", "type": "vmess", "server": value.get("add"),
                    "port": _uri_integer(str(value.get("port", ""))), "uuid": value.get("id"),
                    "alterId": _uri_integer(str(value.get("aid", 0))), "cipher": value.get("scy") or "auto"}
            network = value.get("net") or "tcp"
            node["network"] = network
            tls = value.get("tls", "")
            if tls not in ("", "tls", "none"):
                raise ProxySubscriptionError("VMess URI TLS 参数无效")
            node["tls"] = tls == "tls"
            if value.get("sni"):
                node["servername"] = value["sni"]
            if value.get("fp"):
                node["client-fingerprint"] = value["fp"]
            if value.get("alpn"):
                node["alpn"] = _text(value["alpn"]).split(",")
            if network == "ws":
                node["ws-opts"] = {"path": value.get("path") or "/"}
                if value.get("host"):
                    node["ws-opts"]["headers"] = {"Host": value["host"]}
            elif network == "grpc":
                node["grpc-opts"] = {"grpc-service-name": value.get("path") or ""}
            elif value.get("host") or value.get("path"):
                raise ProxySubscriptionError("TCP URI 含无法解释的传输字段")
            return validate_node(node)
        if line.startswith("ss://"):
            content = line[5:].split("#", 1)[0]
            if "@" not in content:
                # Legacy whole-authority base64, with optional fragment label.
                label = line.partition("#")[2]
                line = "ss://" + _decode64(content).decode("utf-8") + ("#" + label if label else "")
        url = urlsplit(line)
        protocol = {"hy2": "hysteria2", "socks": "socks5", "socks5": "socks5", "https": "http"}.get(url.scheme, url.scheme)
        if protocol not in _FIELDS:
            raise ProxySubscriptionError("不支持此 URI 节点协议")
        if url.path not in ("", "/"):
            raise ProxySubscriptionError("URI 节点路径必须通过显式传输参数声明")
        queries = parse_qsl(url.query, keep_blank_values=True, strict_parsing=True, max_num_fields=32)
        query = {}
        for key, value in queries:
            if key in query:
                raise ProxySubscriptionError("URI 查询参数重复")
            query[key] = value
        allowed = {"type", "security", "sni", "peer", "servername", "host", "path", "serviceName", "service-name",
                   "flow", "fp", "alpn", "pbk", "sid", "encryption", "insecure", "allowInsecure", "allow_insecure",
                   "obfs", "obfs-password", "upmbps", "downmbps", "congestion_control", "udp_relay_mode", "disable_sni", "mode"}
        _keys(query, allowed)
        if any(query.get(k, "0").lower() not in ("", "0", "false") for k in ("insecure", "allowInsecure", "allow_insecure", "disable_sni")):
            raise ProxySubscriptionError("拒绝 URI 中关闭 TLS 证书验证或 SNI 的选项")
        default_port = 443 if url.scheme == "https" or protocol in ("trojan", "vless", "hysteria2", "tuic") else {"http": 80, "socks5": 1080}.get(protocol)
        node = {"name": unquote(url.fragment) or f"导入节点 {ordinal}", "type": protocol,
                "server": url.hostname, "port": url.port if url.port is not None else default_port}
        if url.scheme == "https":
            node["tls"] = True
        username, password = unquote(url.username or ""), unquote(url.password or "")
        if protocol == "ss":
            if not password:
                username, separator, password = _decode64(username).decode("utf-8").partition(":")
                if not separator:
                    raise ProxySubscriptionError("SS URI 缺少加密类型或密码")
            node.update(cipher=username, password=password)
        elif protocol in ("trojan", "hysteria2"):
            node["password"] = username + ((":" + password) if password else "")
        elif protocol in ("vless", "tuic"):
            node["uuid"] = username
            if protocol == "tuic":
                node["password"] = password
        elif protocol in ("http", "socks5"):
            if username or password:
                node.update(username=username, password=password)
        else:
            raise ProxySubscriptionError("此协议没有受支持的 URI 编码")
        remaining = dict(query)
        for key in ("insecure", "allowInsecure", "allow_insecure", "disable_sni"):
            remaining.pop(key, None)
        for key in ("sni", "peer", "servername"):
            if key in remaining:
                target = "servername" if protocol == "vless" else "sni"
                if target in node:
                    raise ProxySubscriptionError("URI 服务器名称参数重复")
                node[target] = remaining.pop(key)
        if "alpn" in remaining:
            node["alpn"] = remaining.pop("alpn").split(",")
        if "fp" in remaining:
            node["client-fingerprint"] = remaining.pop("fp")
        security = remaining.pop("security", None)
        if security is not None:
            if url.scheme == "https" and security != "tls":
                raise ProxySubscriptionError("HTTPS 代理 URI 不允许关闭 TLS")
            if protocol == "ss":
                raise ProxySubscriptionError("SS URI 不支持 security 覆盖字段")
            if security not in ("none", "tls", "reality"):
                raise ProxySubscriptionError("不支持此 URI 安全传输")
            if protocol not in ("vless", "http", "socks5"):
                if security != "tls":
                    raise ProxySubscriptionError("此节点协议不能使用该安全选项")
            else:
                node["tls"] = security != "none"
            if security == "reality":
                if protocol != "vless":
                    raise ProxySubscriptionError("Reality 只支持 VLESS")
                node["reality-opts"] = {"public-key": remaining.pop("pbk", ""), "short-id": remaining.pop("sid", "")}
        if "encryption" in remaining:
            if protocol != "vless" or remaining.pop("encryption") not in ("none", ""):
                raise ProxySubscriptionError("不支持此 URI encryption 参数")
        if "flow" in remaining:
            node["flow"] = remaining.pop("flow")
        if protocol in ("trojan", "vless"):
            network = remaining.pop("type", "tcp")
            node["network"] = network
            if network == "ws":
                node["ws-opts"] = {"path": remaining.pop("path", "/")}
                if "host" in remaining:
                    node["ws-opts"]["headers"] = {"Host": remaining.pop("host")}
            elif network == "grpc":
                if "serviceName" in remaining and "service-name" in remaining:
                    raise ProxySubscriptionError("gRPC service-name 参数重复")
                service = remaining.pop("serviceName", remaining.pop("service-name", ""))
                if remaining.pop("mode", "gun") not in ("gun", ""):
                    raise ProxySubscriptionError("不支持此 gRPC URI 模式")
                node["grpc-opts"] = {"grpc-service-name": service}
        if protocol == "hysteria2":
            for key in ("obfs", "obfs-password"):
                if key in remaining:
                    node[key] = remaining.pop(key)
            for source, target in (("upmbps", "up"), ("downmbps", "down")):
                if source in remaining:
                    node[target] = _uri_integer(remaining.pop(source))
        if protocol == "tuic":
            for source, target in (("congestion_control", "congestion-controller"), ("udp_relay_mode", "udp-relay-mode")):
                if source in remaining:
                    node[target] = remaining.pop(source)
        if remaining:
            raise ProxySubscriptionError("URI 含无法解释或不属于此协议的参数；未静默忽略")
        return validate_node(node)
    except ProxySubscriptionError:
        raise
    except Exception:
        raise ProxySubscriptionError("URI 节点格式无效，未导入该节点") from None


@dataclass(frozen=True)
class SubscriptionReport:
    nodes: tuple[ProxyNode, ...] = field(repr=False)
    warnings: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()
    total_count: int = 0


def _yaml_document(text):
    try:
        from cozone._vendor import yaml
        from cozone._vendor.yaml import tokens
    except ImportError:
        raise ProxySubscriptionError("安全 YAML 解析器尚未打包，已拒绝导入") from None
    try:
        depth = count = 0
        for token in yaml.scan(text):
            count += 1
            if count > MAX_TOKENS:
                raise ProxySubscriptionError("订阅结构超过解析预算")
            if isinstance(token, (tokens.TagToken, tokens.AnchorToken, tokens.AliasToken, tokens.DirectiveToken)):
                raise ProxySubscriptionError("订阅禁止标签、锚点、别名和指令")
            if isinstance(token, (tokens.BlockMappingStartToken, tokens.BlockSequenceStartToken,
                                  tokens.FlowMappingStartToken, tokens.FlowSequenceStartToken)):
                depth += 1
                if depth > MAX_DEPTH:
                    raise ProxySubscriptionError("订阅嵌套超过安全深度")
            elif isinstance(token, (tokens.BlockEndToken, tokens.FlowMappingEndToken, tokens.FlowSequenceEndToken)):
                depth -= 1
        class Loader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                if not isinstance(node, yaml.MappingNode):
                    raise ProxySubscriptionError("订阅映射结构无效")
                result = {}
                for key_node, value_node in node.value:
                    key = self.construct_object(key_node, deep=deep)
                    if not isinstance(key, str) or key in result or key == "<<":
                        raise ProxySubscriptionError("订阅禁止重复键、合并键或非文本键")
                    result[key] = self.construct_object(value_node, deep=deep)
                return result
        return yaml.load(text, Loader=Loader)
    except ProxySubscriptionError:
        raise
    except Exception:
        raise ProxySubscriptionError("订阅 YAML 无效，未导入任何节点") from None


_DANGEROUS_TOP = {"script", "proxy-providers", "rule-providers", "listeners", "external-ui", "external-ui-url", "external-ui-name"}


def parse_subscription_report(text: str | bytes) -> SubscriptionReport:
    try:
        if isinstance(text, bytes):
            if len(text) > MAX_BYTES:
                raise ProxySubscriptionError("订阅超过 1 MiB 上限")
            text = text.decode("utf-8-sig")
        if not isinstance(text, str) or len(text.encode("utf-8")) > MAX_BYTES:
            raise ProxySubscriptionError("订阅超过 1 MiB 上限")
    except UnicodeError:
        raise ProxySubscriptionError("订阅必须是有效 UTF-8 文本") from None
    text = text.strip()
    if not text:
        raise ProxySubscriptionError("订阅为空")
    # Base64 URI lists are a standard subscription carrier, not a new config language.
    if "://" not in text and not text.startswith(("{", "[")) and re.fullmatch(r"[A-Za-z0-9_+/=\-\s]+", text):
        decoded = _decode64("".join(text.split()))
        try:
            text = decoded.decode("utf-8-sig").strip()
        except UnicodeError:
            raise ProxySubscriptionError("base64 订阅必须包含 UTF-8 URI 列表") from None
        if "://" not in text:
            raise ProxySubscriptionError("base64 订阅中没有受支持的节点 URI")
    warnings = []
    first_line = next((line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")), "")
    if re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", first_line):
        values = [line.strip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
        uri = True
    else:
        document = _yaml_document(text)
        if not isinstance(document, dict) or "proxies" not in document:
            raise ProxySubscriptionError("订阅必须包含 proxies 列表或标准节点 URI 列表")
        if set(document) & _DANGEROUS_TOP:
            raise ProxySubscriptionError("整份配置含脚本、外部 provider、listeners 或外部 UI；请单独显式提取节点后导入")
        if len(document) > 1:
            warnings.append(f"已忽略 {len(document) - 1} 个顶层配置区：仅提取 proxies；DNS、TUN、规则、端口、组、认证与控制器设置绝不透传。")
        values = document["proxies"]
        uri = False
    if not isinstance(values, list) or not 1 <= len(values) <= MAX_NODES:
        raise ProxySubscriptionError("订阅必须包含 1–256 个节点")
    nodes, diagnostics, names = [], [], set()
    for index, value in enumerate(values, 1):
        try:
            node = _uri_node(value, index) if uri else validate_node(value)
            if node.name in names:
                raise ProxySubscriptionError("节点名称重复，请修改名称后重新导入")
            names.add(node.name)
            nodes.append(node)
        except ProxySubscriptionError as error:
            diagnostics.append(f"节点 {index}：{error}")
        except Exception:
            diagnostics.append(f"节点 {index}：节点字段类型无效")
    if not nodes:
        warnings.append("没有可导入节点；请查看逐节点诊断。不会保存空订阅或替换原节点。")
    if diagnostics:
        warnings.append(f"共 {len(values)} 个节点，其中 {len(nodes)} 个可导入、{len(diagnostics)} 个被拒绝；确认仅保存通过校验的节点。")
    return SubscriptionReport(tuple(nodes), tuple(warnings), tuple(diagnostics), len(values))


def parse_subscription(text: str | bytes) -> tuple[ProxyNode, ...]:
    """Strict convenience API. Use report/preview to review partial-node diagnostics."""
    report = parse_subscription_report(text)
    if report.diagnostics:
        raise ProxySubscriptionError("部分节点未通过校验，请使用导入预览查看逐节点诊断。" + "；".join(report.diagnostics[:8]))
    return report.nodes


@dataclass(frozen=True)
class SubscriptionPreview:
    subscription_id: str
    name: str
    nodes: tuple[ProxyNode, ...] = field(repr=False)
    url: str = field(default="", repr=False)
    revision: int = 0
    previous_count: int = 0
    digest: str = ""
    warnings: tuple[str, ...] = ()
    diagnostics: tuple[str, ...] = ()
    total_count: int = 0

    def __repr__(self):
        return f"SubscriptionPreview(id={self.subscription_id!r}, count={len(self.nodes)}, revision={self.revision})"

    @property
    def summary(self) -> str:
        return (f"节点 {self.previous_count} → {len(self.nodes)}；拒绝 {len(self.diagnostics)} 个。"
                "仅导入通过类型校验的节点，不启动内核、不测速、不上传订阅。")
