"""tools/privacy_gate.py: the positive controls."""
from __future__ import annotations

import io
import zipfile
import zlib

from tools import privacy_gate as G

NEEDLES = [b"fixture-owner"]


def _zip(**members):  # "__" in a name stands for "/"
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as z:
        for name, body in members.items():
            z.writestr(name.replace("__", "/"), body)
    return out.getvalue()


def test_tree_text_name_and_utf16_are_caught(tmp_path):
    (tmp_path / "ok.txt").write_text("clean", "utf-8")
    assert G.scan_tree(tmp_path, NEEDLES) == []
    (tmp_path / "a.txt").write_text("C:/Users/Fixture-Owner/x", "utf-8")
    (tmp_path / "b.bin").write_bytes("fixture-owner".encode("utf-16-le"))
    (tmp_path / "fixture-owner.md").write_text("", "utf-8")
    assert sorted(G.scan_tree(tmp_path, NEEDLES)) == ["a.txt", "b.bin", "fixture-owner.md"]


def test_zip_nested_zip_and_compressed_modules_are_caught():
    assert G.scan_zip(_zip(a=b"clean"), "z", NEEDLES) == []
    inner = _zip(note=b"by fixture-owner")
    exe = b"MZ" + zlib.compress(b"path fixture-owner here", 9)
    got = G.scan_zip(_zip(**{"i.zip": inner, "COZONE__COZONE.exe": exe}), "z", NEEDLES)
    assert got == ["z!i.zip!note", "z!COZONE/COZONE.exe!PYZ"]
