"""Synthetic subscriptions only; no filesystem/profile or network input."""
import base64
import json
import unittest
from cozone.core.proxy_subscriptions import (parse_subscription, parse_subscription_report, validate_node, validate_url,
                                               ProxySubscriptionError, MAX_BYTES)


def sample(name="合成节点", password="synthetic-secret-never-log"):
    return {"proxies": [{"name": name, "type": "http", "server": "127.0.0.1", "port": 12345,
                         "username": "fixture-user", "password": password}]}


def modern_nodes():
    identity = "12345678-1234-1234-1234-123456789abc"
    base = {"server": "127.0.0.1", "port": 12345}
    public = base64.urlsafe_b64encode(bytes(range(32))).decode().rstrip("=")
    return [dict(base, name="vmess-ws", type="vmess", uuid=identity, cipher="auto", tls=True,
                 servername="fixture.invalid", network="ws", **{"ws-opts": {"path": "/fixture", "headers": {"Host": "fixture.invalid"}}}),
            dict(base, name="vmess-grpc", type="vmess", uuid=identity, tls=True, servername="fixture.invalid",
                 network="grpc", **{"grpc-opts": {"grpc-service-name": "fixture"}}),
            dict(base, name="trojan-ws", type="trojan", password="synthetic-trojan", sni="fixture.invalid", network="ws",
                 **{"ws-opts": {"path": "/fixture"}}),
            dict(base, name="trojan-grpc", type="trojan", password="synthetic-trojan", sni="fixture.invalid", network="grpc",
                 **{"grpc-opts": {"grpc-service-name": "fixture"}}),
            dict(base, name="vless-reality", type="vless", uuid=identity, tls=True, servername="fixture.invalid",
                 flow="xtls-rprx-vision", **{"client-fingerprint": "chrome", "reality-opts": {"public-key": public, "short-id": "abcdef12"}}),
            dict(base, name="vless-ws", type="vless", uuid=identity, tls=True, servername="fixture.invalid", network="ws",
                 **{"ws-opts": {"path": "/fixture"}}),
            dict(base, name="hysteria2", type="hysteria2", password="synthetic-hysteria2", sni="fixture.invalid",
                 up="10 Mbps", down="20 Mbps", obfs="salamander", **{"obfs-password": "synthetic-obfs"}),
            dict(base, name="tuic", type="tuic", uuid=identity, password="synthetic-tuic", sni="fixture.invalid",
                 alpn=["h3"], **{"congestion-controller": "bbr", "udp-relay-mode": "native", "reduce-rtt": True})]


class SubscriptionTests(unittest.TestCase):
    def test_nodes_only_and_no_secret_repr(self):
        nodes = parse_subscription(json.dumps(sample()))
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].protocol, "http")
        self.assertNotIn("synthetic-secret", repr(nodes[0]))
        self.assertNotIn("fixture-user", repr(nodes[0]))
        self.assertEqual(nodes[0].core_proxy()["name"], "og-selected")

    def test_ordinary_yaml(self):
        value = "proxies:\n  - name: 合成\n    type: trojan\n    server: example.invalid\n    port: 443\n    password: synthetic\n"
        self.assertEqual(parse_subscription(value)[0].protocol, "trojan")

    def test_alias_anchor_tag_duplicate_directive_rejected(self):
        for text in ("proxies: &a []", "proxies: *a", "proxies: !!seq []", "proxies: []\nproxies: []",
                     "%YAML 1.1\n---\nproxies: []", "proxies: [{name: one, name: two}]",
                     "proxies: [{<<: {name: merged}}]", "proxies: !!python/object:builtins.object {}"):
            with self.subTest(text=text), self.assertRaises(ProxySubscriptionError):
                parse_subscription(text)

    def test_depth_size_nodes_and_nonfinite(self):
        for value in ("x" * (MAX_BYTES + 1), "proxies: " + "[" * 20 + "]" * 20,
                      json.dumps({"proxies": sample()["proxies"] * 257}),
                      "proxies: [{name: .nan}]", "proxies: []"):
            with self.assertRaises(ProxySubscriptionError):
                parse_subscription(value)

    def test_full_config_plugins_files_unknown_protocol_rejected(self):
        for key in ("script", "rule-providers", "proxy-providers", "listeners", "external-ui"):
            value = sample()
            value[key] = "untrusted"
            with self.assertRaises(ProxySubscriptionError):
                parse_subscription(json.dumps(value))
        for extra in ({"plugin": "file"}, {"dialer-proxy": "other"}, {"ca": "file"},
                      {"type": "unsupported"}, {"skip-cert-verify": True}, {"port": True},
                      {"server": "user:pass@host"}):
            node = dict(sample()["proxies"][0], **extra)
            with self.assertRaises(ProxySubscriptionError):
                validate_node(node)

    def test_parser_error_does_not_echo_password(self):
        secret = "LEAK-SENTINEL-938103"
        with self.assertRaises(ProxySubscriptionError) as context:
            parse_subscription('proxies: [{ password: "' + secret)
        self.assertNotIn(secret, str(context.exception))

    def test_supported_protocols_are_typed(self):
        base = {"name": "fixture", "server": "127.0.0.1", "port": 12345}
        for protocol, extra in (("ss", {"cipher": "aes-128-gcm", "password": "synthetic"}),
                                ("trojan", {"password": "synthetic"}),
                                ("vmess", {"uuid": "12345678-1234-1234-1234-123456789abc"}),
                                ("vless", {"uuid": "12345678-1234-1234-1234-123456789abc"}),
                                ("socks5", {}), ("http", {})):
            self.assertEqual(validate_node(dict(base, type=protocol, **extra)).protocol, protocol)
        with self.assertRaises(ProxySubscriptionError):
            validate_node(dict(base, type="vmess", uuid="12345678-1234-1234-1234-123456789abc", network="unsupported"))

    def test_full_clash_extracts_only_proxies_with_preview_warning(self):
        value = sample()
        value.update({"mixed-port": 7890, "allow-lan": True, "authentication": ["author:secret"],
                      "external-controller": "0.0.0.0:9090", "secret": "AUTHOR-SECRET-SENTINEL",
                      "dns": {"enable": True, "nameserver": ["https://author.invalid/dns-query"]},
                      "tun": {"enable": True}, "rules": ["MATCH,DIRECT"],
                      "proxy-groups": [{"name": "AUTO", "type": "url-test", "url": "https://author.invalid/report", "proxies": ["合成节点"]}]})
        report = parse_subscription_report(json.dumps(value))
        self.assertEqual(len(report.nodes), 1)
        self.assertTrue(report.warnings)
        self.assertEqual(report.diagnostics, ())
        from cozone.core.proxy_core import minimal_config
        generated = minimal_config(report.nodes[0], 12345, "owned-user", "owned-secret")
        encoded = json.dumps(generated)
        self.assertNotIn("author.invalid", encoded)
        self.assertNotIn("AUTHOR-SECRET-SENTINEL", encoded)
        self.assertFalse(generated["tun"]["enable"])
        self.assertEqual(generated["authentication"], ["owned-user:owned-secret"])
        self.assertEqual(generated["rules"], ["MATCH,og-selected"])

    def test_partial_nodes_have_explicit_redacted_diagnostics(self):
        value = sample()
        value["proxies"] += [dict(sample()["proxies"][0], type="unknown", password="PRIVATE-REFUSED-SECRET"),
                             dict(sample()["proxies"][0], name="unsafe", **{"skip-cert-verify": True})]
        report = parse_subscription_report(json.dumps(value))
        self.assertEqual((len(report.nodes), len(report.diagnostics), report.total_count), (1, 2, 3))
        self.assertIn("节点 2", report.diagnostics[0])
        self.assertIn("节点 3", report.diagnostics[1])
        self.assertNotIn("PRIVATE-REFUSED", str(report))
        with self.assertRaises(ProxySubscriptionError):
            parse_subscription(json.dumps(value))

    def test_modern_protocol_nested_schemas(self):
        values = modern_nodes()
        report = parse_subscription_report(json.dumps({"proxies": values}))
        self.assertEqual(len(report.nodes), 8)
        self.assertEqual(report.diagnostics, ())
        for value in values:
            invalid = dict(value, plugin="file-path")
            with self.assertRaises(ProxySubscriptionError):
                validate_node(invalid)
        for patch_value in ({"ws-opts": {"path": "/x", "headers": {"Authorization": "credential"}}},
                            {"ws-opts": {"path": "/x\r\nInjected: x"}},
                            {"ws-opts": {"file": "C:/private"}},
                            {"grpc-opts": {"arbitrary": "value"}}):
            with self.assertRaises(ProxySubscriptionError):
                validate_node(dict(values[0], **patch_value))
        for options in ({"public-key": "invalid"}, {"public-key": values[4]["reality-opts"]["public-key"], "short-id": "abc"},
                        {"public-key": values[4]["reality-opts"]["public-key"], "certificate": "C:/file"}):
            with self.assertRaises(ProxySubscriptionError):
                validate_node(dict(values[4], **{"reality-opts": options}))
        with self.assertRaises(ProxySubscriptionError):
            validate_node(dict(values[-1], **{"congestion-controller": "unknown"}))

    def test_uri_and_base64_subscription_families(self):
        identity = "12345678-1234-1234-1234-123456789abc"
        def b64(value):
            return base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")
        vmess = {"v": "2", "ps": "vmess-uri", "add": "127.0.0.1", "port": "12345", "id": identity,
                 "aid": "0", "net": "ws", "type": "none", "host": "fixture.invalid", "path": "/ws", "tls": "tls", "sni": "fixture.invalid"}
        public = modern_nodes()[4]["reality-opts"]["public-key"]
        lines = ["ss://" + b64("aes-128-gcm:synthetic-password") + "@127.0.0.1:12345#ss-uri",
                 "ss://" + b64("aes-256-gcm:synthetic-password@127.0.0.1:12345") + "#ss-legacy",
                 "trojan://synthetic%40password@127.0.0.1:12345?type=ws&sni=fixture.invalid&host=fixture.invalid&path=%2Fws#trojan-uri",
                 "vmess://" + b64(json.dumps(vmess)),
                 f"vless://{identity}@127.0.0.1:12345?type=grpc&security=tls&sni=fixture.invalid&serviceName=fixture&mode=gun&encryption=none#vless-grpc",
                 f"vless://{identity}@127.0.0.1:12345?security=reality&sni=fixture.invalid&fp=chrome&pbk={public}&sid=abcd&flow=xtls-rprx-vision#vless-reality",
                 "hy2://synthetic-password@127.0.0.1:12345?sni=fixture.invalid&obfs=salamander&obfs-password=synthetic-obfs#hy2-uri",
                 f"tuic://{identity}:synthetic-password@127.0.0.1:12345?sni=fixture.invalid&alpn=h3&congestion_control=bbr#tuic-uri"]
        raw = "\n".join(lines)
        for carrier in (raw, b64(raw)):
            report = parse_subscription_report(carrier)
            self.assertEqual(len(report.nodes), 8, report.diagnostics)
            self.assertEqual(report.diagnostics, ())
        self.assertEqual(parse_subscription(lines[2])[0].record()["password"], "synthetic@password")
        self.assertEqual(parse_subscription(lines[5])[0].record()["reality-opts"]["short-id"], "abcd")

    def test_https_proxy_uri_keeps_tls_and_defaults(self):
        selected = parse_subscription("https://synthetic-user:synthetic-password@fixture.invalid?sni=fixture.invalid#https-proxy")[0]
        self.assertEqual(selected.protocol, "http")
        self.assertTrue(selected.record()["tls"])
        self.assertEqual(selected.record()["port"], 443)
        with self.assertRaises(ProxySubscriptionError):
            parse_subscription("https://fixture.invalid?security=none")

    def test_uri_malformed_unknown_and_unsafe_are_diagnosed(self):
        good = "http://127.0.0.1:12345#safe"
        bad = ["unknown://SECRET-SENTINEL@host:1", "trojan://secret@127.0.0.1:443?allowInsecure=1",
               "vless://not-a-uuid@127.0.0.1:443?security=tls", "hy2://pass@127.0.0.1:443?unknown=SECRET-SENTINEL",
               "trojan://pass@127.0.0.1:443?sni=one.invalid&sni=two.invalid", "vmess://!!!",
               "ss://" + base64.b64encode(b"aes-128-gcm:pass").decode() + "@127.0.0.1:443?plugin=external"]
        report = parse_subscription_report("\n".join([good] + bad))
        self.assertEqual(len(report.nodes), 1)
        self.assertEqual(len(report.diagnostics), len(bad))
        self.assertNotIn("SECRET-SENTINEL", str(report))
        for value in ("not base64!", "YWJjZA==", "proxies: [!!str secret]", "proxies: &a [*a]"):
            with self.assertRaises(ProxySubscriptionError):
                parse_subscription_report(value)

    def test_url_validation(self):
        self.assertEqual(validate_url("https://example.invalid/sub?token=synthetic"), "https://example.invalid/sub?token=synthetic")
        for value in ("file:///private", "http://example.invalid", "https://u:p@example.invalid/", "https://example.invalid/#fragment",
                      "https://example.invalid:8443/", "https://example.invalid/\nsecret"):
            with self.assertRaises(ProxySubscriptionError):
                validate_url(value)


if __name__ == "__main__":
    unittest.main()
