"""Offline checks for the pinned vendored source and native asset lock."""
import hashlib
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Standalone tool tests establish the repository import path before these imports.
from cozone._vendor import qrcodegen, yaml  # noqa: E402
from tools import v026_native_assets as native  # noqa: E402
from tools import v026_native_sources as sources  # noqa: E402


class VendorAssetTests(unittest.TestCase):
    def test_vendor_file_digests(self):
        root = ROOT / "cozone" / "_vendor"
        manifest = json.loads((root / "SOURCES.json").read_text(encoding="utf-8"))
        for name, digest in manifest["files_sha256"].items():
            with self.subTest(path=name):
                self.assertEqual(hashlib.sha256((root / name).read_bytes()).hexdigest(), digest)
        self.assertEqual(manifest["dependencies"][0]["source_sha256"], "d584d9ec91ad65861cc08d42e834324ef890a082e591037abe114850ff7bbc3e")
        self.assertEqual(manifest["dependencies"][1]["source_sha256"], "9f4ed1dd201dcb92b1bc0d6e14f46c754bcff0ce48580c5d7e8ace8f6926c8ef")
        self.assertEqual(manifest["files_sha256"]["qrcodegen.py"], manifest["dependencies"][1]["source_sha256"])

    def test_yaml_safe_loader_and_scanner(self):
        self.assertFalse(yaml.__with_libyaml__)
        self.assertEqual(yaml.safe_load("proxies:\n  - name: demo\n"), {"proxies": [{"name": "demo"}]})
        self.assertTrue(any(isinstance(t, yaml.tokens.AnchorToken) for t in yaml.scan("x: &a 1\n")))
        with self.assertRaises(yaml.constructor.ConstructorError):
            yaml.safe_load("!!python/object/apply:os.system ['invalid']")

    def test_qr_known_shape(self):
        qr = qrcodegen.QrCode.encode_text("HELLO WORLD", qrcodegen.QrCode.Ecc.LOW)
        self.assertEqual(qr.get_size(), 21)
        self.assertTrue(qr.get_module(0, 0))
        self.assertFalse(qr.get_module(1, 1))

    def test_native_lock_pins(self):
        lock = json.loads(native.LOCK.read_text(encoding="utf-8"))
        self.assertEqual(lock["executable_sha256"], native.UPSTREAM_EXE_SHA256)
        self.assertEqual(lock["archive_sha256"], native.ZIP_SHA256)
        self.assertEqual(lock["source"]["sha256"], native.SOURCE_SHA256)
        self.assertFalse(lock["distribution_ready"])
        dependency_lock = native.LOCK.parent / "dependency-lock.json"
        self.assertEqual(hashlib.sha256(dependency_lock.read_bytes()).hexdigest(), lock["dependency_sources"]["manifest_sha256"])
        modules = json.loads(dependency_lock.read_text(encoding="utf-8"))["modules"]
        self.assertEqual(len(modules), 119)
        self.assertTrue(all(m["status"] == "verified" and m["notices"] for m in modules))
        replacement = [m for m in modules if m.get("replaced")]
        self.assertEqual([(m["declared_path"], m["path"]) for m in replacement], [("google.golang.org/protobuf", "github.com/metacubex/protobuf-go")])
        self.assertEqual(hashlib.sha256((native.LOCK.parent / "GPL-3.0-LICENSE").read_bytes()).hexdigest(), lock["source"]["files_sha256"]["LICENSE"])

    def test_selfbuild_lock_has_distinct_identity(self):
        lock = json.loads((native.LOCK.parent / "selfbuild-lock.json").read_text(encoding="utf-8"))
        self.assertEqual(lock["executable_sha256"], "8a8f434f4f37d75d871645f51e62eca042e4fd76da470cc81f4c4705eac44905")
        self.assertEqual(lock["executable_sha256"], native.EXE_SHA256)
        self.assertNotEqual(lock["executable_sha256"], native.UPSTREAM_EXE_SHA256)
        self.assertEqual(lock["source_file_mismatches"], 0)
        self.assertEqual(lock["build_exit_code"], 0)
        self.assertEqual(lock["build_environment"]["GOTOOLCHAIN"], "local")
        self.assertEqual(lock["dependency_lock_sha256"], hashlib.sha256((native.LOCK.parent / "dependency-lock.json").read_bytes()).hexdigest())
        candidate = json.loads((native.LOCK.parent / "selfbuild-candidate.json").read_text(encoding="utf-8"))
        self.assertTrue(candidate["material_ready"])
        self.assertTrue(candidate["functional_ready"])
        self.assertTrue(candidate["distribution_ready"])
        self.assertNotIn("executable_cache_path", candidate)
        self.assertNotIn("source_bundle_cache_path", candidate)
        self.assertEqual(candidate["executable_sha256"], lock["executable_sha256"])
        self.assertEqual(candidate["source_bundle_sha256"], lock["source_bundle_sha256"])
        self.assertEqual(candidate["source_bundle_size"], lock["source_bundle_size"])

    def test_go_replacement_without_original_sum(self):
        text = "dep\texample.org/first\tv1.0.0\th1:first\n" + \
               "dep\texample.org/replaced\tv1.0.1\n" + \
               "=>\texample.org/fork\tv1.0.2\th1:fork\n"
        modules = sources.dependencies(text)
        self.assertEqual(len(modules), 2)
        self.assertEqual(modules[0]["path"], "example.org/first")
        self.assertEqual(modules[1]["declared_path"], "example.org/replaced")
        self.assertEqual(modules[1]["path"], "example.org/fork")
        self.assertEqual(sources.escape("github.com/RyuaNerin/go-krypto"), "github.com/!ryua!nerin/go-krypto")

    def test_native_verifier_rejects_mismatch(self):
        with self.assertRaises(ValueError):
            native.verify_file(native.LOCK, native.EXE_SHA256)

    def test_runtime_inventory_contains_native_catalog_and_notices(self):
        metadata = json.loads((ROOT / native.DISTRIBUTION).read_text(encoding="utf-8"))
        self.assertEqual(metadata["source_companion"]["embedded_modules"], 119)
        self.assertEqual(metadata["source_companion"]["notice_files"], 159)
        self.assertEqual(metadata["source_companion"]["sha256"], native.MATERIAL_SHA256)
        rows = native.packaging_inputs(ROOT)
        self.assertEqual({Path(source).relative_to(ROOT).as_posix() for source, _ in rows}, native.RUNTIME_PATHS | {native.DISTRIBUTION})
        self.assertFalse(any(source.endswith(".zip") for source, _ in rows))
        self.assertTrue(native.is_pinned_runtime_binary(ROOT / native.EXE_RELATIVE, ROOT))
        self.assertFalse(native.is_pinned_runtime_binary(ROOT / "assets/native/another.exe", ROOT))

    def test_packaging_gate_rejects_pending_metadata_and_wrong_paths(self):
        with tempfile.TemporaryDirectory(prefix="og-native-gate-") as temporary:
            root = Path(temporary)
            target = root / native.DISTRIBUTION
            target.parent.mkdir(parents=True)
            target.write_text(json.dumps({"schema": 1, "functional_ready": False, "distribution_ready": False}), encoding="utf-8")
            with self.assertRaises(ValueError):
                native.packaging_inputs(root)
            metadata = json.loads((ROOT / native.DISTRIBUTION).read_text(encoding="utf-8"))
            metadata.update(functional_ready=True, distribution_ready=True)
            metadata["runtime_files"][native.EXE_RELATIVE]["sha256"] = "0" * 64
            target.write_text(json.dumps(metadata), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "pinned executable identity"):
                native.packaging_inputs(root)
        for value in ("../core.exe", "/absolute", "C:/core.exe", "dir\\core.exe", "./core.exe", "a//b"):
            with self.subTest(value=value), self.assertRaises(ValueError):
                native.ordinary_relative(value)

    def test_native_verifier_rejects_same_size_wrong_bytes(self):
        with tempfile.TemporaryDirectory(prefix="og-native-sha-") as temporary:
            target = Path(temporary) / "asset.exe"
            target.write_bytes(b"altered")
            with self.assertRaises(ValueError):
                native.verify_file(target, hashlib.sha256(b"trusted").hexdigest(), 7)


if __name__ == "__main__":
    unittest.main()
