"""DPAPI and transactional tests with only freshly generated test secrets."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from cozone.core.proxy_secrets import DPAPISecrets, ProxySecretError, private_write
from cozone.core.proxy_store import ProxyStore, ProxyStoreError
from test_v026_proxy_subscriptions import sample


class MemorySecrets:
    """Not production crypto: synthetic in-memory vault used only to inject failures."""
    def __init__(self):
        self.values = {}
    def protect(self, raw):
        key = "encrypted-test-reference-" + str(len(self.values))
        self.values[key] = raw
        return key
    def unprotect(self, key):
        return self.values[key]


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="og-proxy-test-")
        self.path = Path(self.temp.name) / "private" / "store.dpapi"
        self.vault = MemorySecrets()
        self.store = ProxyStore(self.path, secrets_backend=self.vault)
    def tearDown(self):
        self.temp.cleanup()

    def test_preview_has_no_side_effect_and_confirm_encrypted(self):
        preview = self.store.preview(json.dumps(sample()), url="https://example.invalid/?token=only-synthetic")
        self.assertFalse(self.path.exists())
        self.assertNotIn("only-synthetic", repr(preview))
        self.store.confirm(preview)
        raw = self.path.read_bytes()
        for secret in (b"only-synthetic", b"fixture-user", b"synthetic-secret", b"127.0.0.1"):
            self.assertNotIn(secret, raw)
        self.assertEqual(len(self.store.nodes()), 1)
        metadata = self.store.subscriptions()[0]
        self.assertEqual(set(metadata), {"id", "name", "count", "refreshable"})
        self.assertTrue(metadata["refreshable"])

    def test_stale_preview_and_save_failure_preserve_bytes(self):
        preview = self.store.preview(json.dumps(sample()))
        stale = self.store.preview(json.dumps(sample("different")))
        self.store.confirm(preview)
        old = self.path.read_bytes()
        with self.assertRaises(ProxyStoreError):
            self.store.confirm(stale)
        with patch("cozone.core.proxy_store.private_write", side_effect=OSError("sensitive-path")):
            with self.assertRaises(ProxyStoreError) as context:
                self.store.confirm(self.store.preview(json.dumps(sample("new"))))
        self.assertNotIn("sensitive-path", str(context.exception))
        self.assertEqual(old, self.path.read_bytes())

    def test_refresh_selection_and_remove(self):
        self.store.confirm(self.store.preview(json.dumps(sample()), url="https://example.invalid/"))
        node = self.store.nodes()[0]
        self.store.select(node.id)
        ident = self.store.subscriptions()[0]["id"]
        self.assertEqual(self.store.refresh_source(ident)[1], "https://example.invalid/")
        self.assertEqual(self.store.selected_id, node.id)
        self.store.confirm(self.store.preview(json.dumps(sample("new")), subscription_id=ident))
        self.assertEqual(self.store.selected_id, "")
        self.store.remove(ident)
        self.assertEqual(self.store.nodes(), ())

    def test_corruption_fails_closed(self):
        self.path.parent.mkdir()
        self.path.write_text('{"version":1,"protected":"missing"}')
        original = self.path.read_bytes()
        with self.assertRaises(ProxyStoreError):
            self.store.nodes()
        self.assertEqual(self.path.read_bytes(), original)

    def test_atomic_private_write_cleanup(self):
        private_write(self.path, b"old-synthetic")
        with patch("cozone.core.proxy_secrets.os.replace", side_effect=OSError("full-disk")):
            with self.assertRaises(OSError):
                private_write(self.path, b"new-synthetic")
        self.assertEqual(self.path.read_bytes(), b"old-synthetic")
        self.assertEqual([p.name for p in self.path.parent.iterdir()], ["store.dpapi"])

    @unittest.skipUnless(os.name == "nt", "Windows DACL")
    def test_private_file_dacl_has_only_current_user_allow(self):
        import ctypes
        from ctypes import wintypes as wt
        from cozone.core.proxy_secrets import _current_sid
        private_write(self.path, b"synthetic-private-file")
        adv = ctypes.WinDLL("advapi32", use_last_error=True)
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.LocalFree.argtypes = [ctypes.c_void_p]
        adv.GetFileSecurityW.argtypes = [wt.LPCWSTR, wt.DWORD, ctypes.c_void_p, wt.DWORD, ctypes.POINTER(wt.DWORD)]
        adv.GetSecurityDescriptorDacl.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.BOOL),
                                                 ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(wt.BOOL)]
        adv.GetAce.argtypes = [ctypes.c_void_p, wt.DWORD, ctypes.POINTER(ctypes.c_void_p)]
        adv.ConvertSidToStringSidW.argtypes = [ctypes.c_void_p, ctypes.POINTER(wt.LPWSTR)]
        for path in (self.path.parent, self.path):
            needed = wt.DWORD()
            adv.GetFileSecurityW(str(path), 4, None, 0, ctypes.byref(needed))
            descriptor = ctypes.create_string_buffer(needed.value)
            self.assertTrue(adv.GetFileSecurityW(str(path), 4, descriptor, needed, ctypes.byref(needed)))
            present, defaulted, acl = wt.BOOL(), wt.BOOL(), ctypes.c_void_p()
            self.assertTrue(adv.GetSecurityDescriptorDacl(descriptor, ctypes.byref(present), ctypes.byref(acl), ctypes.byref(defaulted)))
            self.assertTrue(present.value)
            self.assertTrue(acl.value)
            # ACL header: revision(1), reserved(1), size(2), ACE count(2).
            count = ctypes.c_ushort.from_address(acl.value + 4).value
            self.assertEqual(count, 1)
            ace = ctypes.c_void_p()
            self.assertTrue(adv.GetAce(acl, 0, ctypes.byref(ace)))
            self.assertEqual(ctypes.c_ubyte.from_address(ace.value).value, 0)  # ACCESS_ALLOWED_ACE
            sid = wt.LPWSTR()
            self.assertTrue(adv.ConvertSidToStringSidW(ace.value + 8, ctypes.byref(sid)))
            try:
                self.assertEqual(sid.value, _current_sid())
            finally:
                kernel.LocalFree(sid)

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_sensitive_modern_subscription_and_uri_refresh_are_dpapi_only(self):
        import base64
        from test_v026_proxy_subscriptions import modern_nodes
        store = ProxyStore(self.path)
        values = modern_nodes()
        values += [dict(values[0], name="refused", plugin="PRIVATE-REFUSED-SENTINEL")]
        config = {"proxies": values, "tun": {"enable": True}, "rules": ["MATCH,DIRECT"]}
        url = "https://example.invalid/sub?token=PRIVATE-URL-SENTINEL"
        preview = store.preview(json.dumps(config), url=url)
        self.assertEqual((len(preview.nodes), len(preview.diagnostics)), (8, 1))
        self.assertTrue(preview.warnings)
        self.assertFalse(self.path.exists())
        store.confirm(preview)
        encrypted = self.path.read_bytes()
        for secret in (b"PRIVATE-URL", b"synthetic-trojan", b"synthetic-tuic", b"synthetic-obfs", b"reality-opts", b"PRIVATE-REFUSED"):
            self.assertNotIn(secret, encrypted)
        decoded_nodes = ProxyStore(self.path).nodes()
        self.assertEqual(len(decoded_nodes), 8)
        self.assertTrue(any("reality-opts" in n.record() for n in decoded_nodes))
        ident = store.subscriptions()[0]["id"]
        uri = "trojan://PRIVATE-URI-PASSWORD@127.0.0.1:443?sni=fixture.invalid#uri-node"
        carrier = base64.b64encode(uri.encode()).decode()
        refresh = store.preview(carrier, name="updated", url=url, subscription_id=ident)
        before = self.path.read_bytes()
        self.assertEqual(len(store.nodes()), 8)
        self.assertEqual(before, self.path.read_bytes())
        store.confirm(refresh)
        self.assertEqual(store.nodes()[0].record()["password"], "PRIVATE-URI-PASSWORD")
        self.assertNotIn(b"PRIVATE-URI", self.path.read_bytes())

    @unittest.skipUnless(os.name == "nt", "Windows DPAPI")
    def test_real_dpapi_roundtrip_and_corruption(self):
        backend = DPAPISecrets()
        protected = backend.protect(b"SYNTHETIC-DPAPI-SECRET-331")
        self.assertNotIn("SYNTHETIC", protected)
        self.assertEqual(backend.unprotect(protected), b"SYNTHETIC-DPAPI-SECRET-331")
        with self.assertRaises(ProxySecretError):
            backend.unprotect("!notbase64!")
        with self.assertRaises(ProxySecretError):
            backend.unprotect("YWJjZA==")
        store = ProxyStore(self.path)
        store.confirm(store.preview(json.dumps(sample()), url="https://example.invalid/?only=synthetic"))
        self.assertEqual(len(ProxyStore(self.path).nodes()), 1)
        self.assertNotIn(b"synthetic", self.path.read_bytes())


if __name__ == "__main__":
    unittest.main()
