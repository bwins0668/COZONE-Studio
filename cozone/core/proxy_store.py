"""Independent, lazy, DPAPI-encrypted proxy subscription repository."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import secrets

from .proxy_lock import mutation_lock, path_lock
from .proxy_secrets import DPAPISecrets, private_write
from .proxy_subscriptions import (ProxyNode, SubscriptionPreview,
                                  parse_subscription_report, validate_node, validate_url, _text, MAX_NODES)

MAX_STORE_BYTES = 8 * 1024 * 1024


class ProxyStoreError(RuntimeError):
    pass


class ProxyStore:
    """One encrypted envelope, no long-lived plaintext document cache.

    Same-path instances share a local lock; mutations additionally lock the
    private lockfile across processes before rechecking their preview revision.
    Reading/constructing an absent store remains side-effect free.
    """
    def __init__(self, path=None, *, secrets_backend=None):
        local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        self.path = Path(path) if path else local / "COZONE" / "proxy" / "subscriptions.dpapi"
        self.secrets = secrets_backend or DPAPISecrets()
        self._shared = path_lock(self.path)
        self._lock = self._shared.lock

    def _load(self, *, with_nodes=False):
        if not self.path.exists():
            empty = {"version": 1, "revision": 0, "selected": "", "subscriptions": []}
            return (empty, {}) if with_nodes else empty
        try:
            if self.path.is_symlink() or getattr(self.path.lstat(), "st_file_attributes", 0) & 0x400:
                raise ValueError
            if self.path.stat().st_size > MAX_STORE_BYTES:
                raise ValueError
            envelope = json.loads(self.path.read_text("ascii"))
            if set(envelope) != {"version", "protected"} or envelope["version"] != 1:
                raise ValueError
            result = json.loads(self.secrets.unprotect(envelope["protected"]))
            if set(result) != {"version", "revision", "selected", "subscriptions"} or result["version"] != 1:
                raise ValueError
            if type(result["revision"]) is not int or result["revision"] < 0 or not isinstance(result["selected"], str):
                raise ValueError
            if not isinstance(result["subscriptions"], list) or len(result["subscriptions"]) > 32:
                raise ValueError
            ids, node_ids, node_map = set(), set(), {}
            for entry in result["subscriptions"]:
                if set(entry) != {"id", "name", "url", "nodes"} or not isinstance(entry["id"], str) or entry["id"] in ids:
                    raise ValueError
                ids.add(entry["id"])
                _text(entry["name"], 128)
                if entry["url"]:
                    validate_url(entry["url"])
                if not isinstance(entry["nodes"], list) or not 1 <= len(entry["nodes"]) <= MAX_NODES:
                    raise ValueError
                nodes = tuple(validate_node(item) for item in entry["nodes"])
                node_map[entry["id"]] = nodes
                node_ids.update(node.id for node in nodes)
            if result["selected"] and result["selected"] not in node_ids:
                raise ValueError
            return (result, node_map) if with_nodes else result
        except Exception:
            raise ProxyStoreError("无法读取代理凭据；原文件未更改（用户不匹配、损坏或权限问题）") from None

    @contextmanager
    def _mutation(self):
        with self._lock:
            try:
                with mutation_lock(self.path):
                    yield
            except ProxyStoreError:
                raise
            except Exception:
                raise ProxyStoreError("代理凭据正被占用或无法保存；原文件未提交更改") from None

    def _save(self, document):
        try:
            document = dict(document, revision=document["revision"] + 1)
            plain = json.dumps(document, ensure_ascii=True, separators=(",", ":")).encode()
            envelope = {"version": 1, "protected": self.secrets.protect(plain)}
            encoded = json.dumps(envelope, separators=(",", ":")).encode("ascii")
            # The final encrypted/base64 envelope, not just its plaintext, must
            # obey the very same quota enforced by the next read.
            if len(encoded) > MAX_STORE_BYTES:
                raise ProxyStoreError("代理凭据超过8MiB安全上限；原文件未更改，请减少节点或订阅后重试")
            private_write(self.path, encoded)
        except ProxyStoreError:
            raise
        except Exception:
            raise ProxyStoreError("代理凭据保存失败；未提交本次更改") from None

    @staticmethod
    def _metadata(doc):
        return tuple({"id": item["id"], "name": item["name"], "count": len(item["nodes"]),
                      "refreshable": bool(item["url"])} for item in doc["subscriptions"])

    def snapshot(self, preferred_subscription=None):
        """One-operation read for GUI reload; only selected subscription nodes.

        Callers may retain nodes already required for selection, but no decrypted
        full document, URL or unrelated node credentials are cached by the store.
        """
        with self._lock:
            doc, nodes = self._load(with_nodes=True)
            ident = preferred_subscription if preferred_subscription in nodes else next(iter(nodes), None)
            return {"subscriptions": self._metadata(doc), "subscription_id": ident,
                    "nodes": nodes.get(ident, ()), "selected_id": doc["selected"]}

    def subscriptions(self) -> tuple[dict, ...]:
        with self._lock:
            return self._metadata(self._load())

    def nodes(self, subscription_id=None) -> tuple[ProxyNode, ...]:
        with self._lock:
            _, mapping = self._load(with_nodes=True)
            return tuple(node for ident, nodes in mapping.items()
                         if subscription_id is None or ident == subscription_id for node in nodes)

    @property
    def selected_id(self):
        with self._lock:
            return self._load()["selected"]

    def preview(self, text, *, name="我的订阅", url="", subscription_id=None) -> SubscriptionPreview:
        _text(name, 128)
        if url:
            validate_url(url)
        report = parse_subscription_report(text)
        nodes = report.nodes
        with self._lock:
            doc = self._load()
            previous = next((x for x in doc["subscriptions"] if x["id"] == subscription_id), None)
            if subscription_id is not None and previous is None:
                raise ProxyStoreError("订阅不存在，无法生成刷新预览")
            ident = subscription_id or secrets.token_hex(12)
            digest = hashlib.sha256(json.dumps([n.record() for n in nodes], sort_keys=True).encode()).hexdigest()
            return SubscriptionPreview(ident, name, nodes, url, doc["revision"], len(previous["nodes"]) if previous else 0, digest,
                                       warnings=report.warnings, diagnostics=report.diagnostics, total_count=report.total_count)

    def confirm(self, preview: SubscriptionPreview):
        if not isinstance(preview, SubscriptionPreview):
            raise ProxyStoreError("请先生成导入预览")
        with self._mutation():
            doc, node_map = self._load(with_nodes=True)
            if doc["revision"] != preview.revision:
                raise ProxyStoreError("预览已过期，请重新预览后确认")
            _text(preview.name, 128)
            if preview.url:
                validate_url(preview.url)
            nodes = tuple(validate_node(n.record()) for n in preview.nodes)
            if not 1 <= len(nodes) <= MAX_NODES:
                raise ProxyStoreError("预览节点数量无效")
            entry = {"id": preview.subscription_id, "name": preview.name, "url": preview.url,
                     "nodes": [n.record() for n in nodes]}
            entries = [x for x in doc["subscriptions"] if x["id"] != preview.subscription_id]
            if len(entries) >= 32:
                raise ProxyStoreError("最多保存32个订阅")
            entries.append(entry)
            doc["subscriptions"] = entries
            ids = {node.id for ident, values in node_map.items() if ident != preview.subscription_id for node in values}
            ids.update(node.id for node in nodes)
            if doc["selected"] not in ids:
                doc["selected"] = ""
            self._save(doc)

    def refresh_source(self, subscription_id):
        with self._lock:
            item = next((x for x in self._load()["subscriptions"] if x["id"] == subscription_id), None)
            if not item or not item["url"]:
                raise ProxyStoreError("此订阅没有可刷新的HTTPS地址")
            return item["name"], item["url"]

    def select(self, node_id):
        with self._mutation():
            doc, mapping = self._load(with_nodes=True)
            if node_id not in {node.id for nodes in mapping.values() for node in nodes}:
                raise ProxyStoreError("所选节点已不存在")
            doc["selected"] = node_id
            self._save(doc)

    def remove(self, subscription_id):
        with self._mutation():
            doc, mapping = self._load(with_nodes=True)
            doc["subscriptions"] = [x for x in doc["subscriptions"] if x["id"] != subscription_id]
            if doc["selected"] not in {node.id for ident, nodes in mapping.items() if ident != subscription_id for node in nodes}:
                doc["selected"] = ""
            self._save(doc)

    def close(self):
        pass  # no retained plaintext cache and no long-lived DB/file handle
