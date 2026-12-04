"""Native QR tests; application imports only after six environment paths are isolated.

Structural tests are not a decoder oracle. Set OG_TEST_QR_ORACLE_DIR to one
explicitly SHA-verified, safely unpacked development-only zxing-cpp wheel. No
pip install or product dependency is needed; pristine QR pixels are supplied
through Python's 2-D grayscale memoryview, without NumPy/Pillow.

Verified developer oracle: zxing-cpp 3.1.1, CPython 3.12 abi3 win_amd64,
SHA256 29f98a91148171460b47a942d137ecc90c4b8097636f23cca65263a56bb025d3.
Official hash source: https://pypi.org/pypi/zxing-cpp/3.1.1/json
Wheel: https://files.pythonhosted.org/packages/7d/14/055c5a68a50bdde8378ced94e63f9ce340311e51c87b947f9b95fe69f51a/zxing_cpp-3.1.1-cp312-abi3-win_amd64.whl
The oracle is not vendored, packaged, installed into a venv, or a runtime import.
Without an explicit verified oracle or preinstalled decoder, skip honestly.
"""
from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import textwrap

import pytest

ROOT = Path(__file__).resolve().parents[1]
ORACLE_DIR = os.environ.get("OG_TEST_QR_ORACLE_DIR", "")
HAS_DECODER = bool(ORACLE_DIR) or any(importlib.util.find_spec(name) for name in ("zxingcpp", "cv2"))


def run_isolated(tmp_path, source, timeout=30):
    env = dict(os.environ, OG_BT_LOOPBACK="1", QT_QPA_PLATFORM="offscreen", PYTHONDONTWRITEBYTECODE="1")
    for key in ("USERPROFILE", "HOME", "APPDATA", "LOCALAPPDATA", "TEMP", "TMP"):
        folder = tmp_path / key
        folder.mkdir(exist_ok=True)
        env[key] = str(folder)
    code = "import sys; sys.path.insert(0, " + repr(str(ROOT)) + ")\n"
    if ORACLE_DIR:
        # Explicit single verified unpack directory; not site.addsitedir (.pth
        # execution), not PYTHONPATH (ignored under -I), no venv mutation.
        code += "sys.path.insert(0, " + repr(str(Path(ORACLE_DIR).resolve())) + ")\n"
    code += textwrap.dedent(source)
    result = subprocess.run([sys.executable, "-I", "-B", "-c", code], cwd=tmp_path, env=env,
                            capture_output=True, text=True, encoding="utf-8", timeout=timeout)
    assert result.returncode == 0, result.stdout + "\n" + result.stderr


def test_matrix_structure_real_finders_and_exact_input(tmp_path):
    run_isolated(tmp_path, '''
from cozone.core.resource_qr import make_qr_matrix
from cozone._vendor.qrcodegen import QrCode, QrSegment
for text in ("01234567", "HELLO WORLD", "magnet:?xt=urn:btih:"+"a"*40, "中文资源 😀"):
    matrix = make_qr_matrix(text)
    n = len(matrix)
    assert isinstance(matrix, tuple) and all(isinstance(row, tuple) for row in matrix)
    assert 21 <= n <= 177 and (n-21)%4 == 0
    assert all(type(bit) is bool for row in matrix for bit in row)
    # Actual standard 7x7 finder patterns, not a generic checkerboard.
    for ox, oy in ((0,0),(n-7,0),(0,n-7)):
        for y in range(7):
            for x in range(7):
                expected = x in (0,6) or y in (0,6) or (2 <= x <= 4 and 2 <= y <= 4)
                assert matrix[oy+y][ox+x] == expected
    assert matrix[n-8][8]  # mandatory dark module
assert make_qr_matrix("abc") != make_qr_matrix("abc ")  # do not strip text
# Inspect segmentation directly for UTF-8 ECI; this is NOT independent decode proof.
from unittest.mock import patch
original = QrCode.encode_segments
seen = []
def encode(segs, *args, **kwargs):
    seen.extend(segs)
    return original(segs, *args, **kwargs)
with patch.object(QrCode, "encode_segments", side_effect=encode):
    make_qr_matrix("中文")
assert seen[0].get_mode() == QrSegment.Mode.ECI
assert seen[1].get_num_chars() == len("中文".encode("utf-8"))
''')


def test_capacity_unicode_and_missing_encoder_never_truncate(tmp_path):
    run_isolated(tmp_path, '''
import sys
from unittest.mock import patch
from cozone.core.resource_qr import make_qr_matrix, ResourceQrError, MAX_QR_BYTES
for text in (None, "", "x\\x00y", "\\ud800", "x"*(MAX_QR_BYTES+1), "中"*800):
    try:
        make_qr_matrix(text)
    except ResourceQrError:
        pass
    else:
        raise AssertionError("must refuse without truncation")
with patch.dict(sys.modules, {"cozone._vendor.qrcodegen": None}):
    try:
        make_qr_matrix("abc")
    except ResourceQrError as error:
        assert "尚未就绪" in str(error)
    else:
        raise AssertionError("must not draw a fake QR fallback")
''')


def test_qt_exact_white_quiet_zone_pixels_and_png(tmp_path):
    run_isolated(tmp_path, '''
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage
from cozone.gui.resource_qr_dialog import ResourceQrDialog, QUIET_ZONE, MODULE_PIXELS
app = QApplication([])
text = "magnet:?xt=urn:btih:" + "1234567890abcdef"*2 + "12345678&dn=%E4%B8%AD%E6%96%87"
dialog = ResourceQrDialog(text)
image = dialog.image
s = MODULE_PIXELS; n = len(dialog.matrix)
assert image.width() == image.height() == (n+QUIET_ZONE*2)*s
for y in range(image.height()):
    for x in range(image.width()):
        mx, my = x//s-QUIET_ZONE, y//s-QUIET_ZONE
        dark = 0 <= mx < n and 0 <= my < n and dialog.matrix[my][mx]
        rgb = image.pixelColor(x,y)
        assert rgb.red() == rgb.green() == rgb.blue() == (0 if dark else 255)
        assert rgb.alpha() == 255
out = Path("resource.png")
assert dialog.save_image(out) == str(out)
assert out.read_bytes().startswith(b"\\x89PNG\\r\\n\\x1a\\n")
assert QImage(str(out)) == image
try:
    dialog.save_image(Path("missing") / "no.png")
except OSError:
    pass
else:
    raise AssertionError("save failure must be visible")
dialog.close()
''')


@pytest.mark.skipif(not HAS_DECODER, reason="Independent QR decoder not installed; no self-roundtrip substitution")
def test_independent_decoder_vectors_exact_roundtrip(tmp_path):
    run_isolated(tmp_path, '''
import importlib.util
from pathlib import Path
from PySide6.QtWidgets import QApplication
from PySide6.QtGui import QImage
from cozone.gui.resource_qr_dialog import ResourceQrDialog
app = QApplication([])
magnet = "magnet:?xt=urn:btih:" + "0123456789abcdef"*2 + "01234567"
long_magnet = magnet + "&dn=%E4%B8%AD%E6%96%87%20resource" + "".join(
    "&tr=https%3A%2F%2Ftracker"+str(i)+".example.test%3A443%2Fannounce" for i in range(28))
vectors = ("01234567", "HELLO WORLD", "https://example.test/resource?q=a%2Bb&title=%E4%B8%AD",
           magnet, "中文资源 😀 / 精确UTF-8", "中文磁力链接："+magnet, long_magnet)
for index, text in enumerate(vectors):
    dialog = ResourceQrDialog(text)
    image = Path(str(index)+".png"); dialog.save_image(image)
    if importlib.util.find_spec("zxingcpp"):
        import zxingcpp
        import os
        if os.environ.get("OG_TEST_QR_ORACLE_DIR"):
            assert Path(zxingcpp.__file__).resolve().is_relative_to(Path(os.environ["OG_TEST_QR_ORACLE_DIR"]).resolve())
        gray = QImage(str(image)).convertToFormat(QImage.Format.Format_Grayscale8)
        width, height, stride = gray.width(), gray.height(), gray.bytesPerLine()
        raw = bytes(gray.constBits())
        pixels = bytearray(width*height)
        for row in range(height):
            pixels[row*width:(row+1)*width] = raw[row*stride:row*stride+width]
        buffer = memoryview(pixels).cast("B", shape=[height,width])
        # Independent native ZXing decoder, not Nayuki encode/decode self-check.
        result = zxingcpp.read_barcode(buffer, formats=zxingcpp.BarcodeFormat.QRCode)
        assert result is not None and result.text == text, (index, result)
        assert result.bytes == text.encode("utf-8"), (index, result.bytes)
    else:
        import cv2
        decoded, points, _ = cv2.QRCodeDetector().detectAndDecode(cv2.imread(str(image)))
        assert points is not None and decoded == text, (text, decoded)
    dialog.close()
''')
