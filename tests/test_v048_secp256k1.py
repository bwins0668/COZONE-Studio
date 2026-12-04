"""v0.48 P3d secp256k1 设备签名：已知公钥向量 + 签名/验证往返 + 确定性（纯逻辑，禁网）。"""
from __future__ import annotations

import hashlib

import pytest

from cozone.engines import secp256k1 as S

G_UNCOMPRESSED = bytes([4]) + S.GX.to_bytes(32, "big") + S.GY.to_bytes(32, "big")
# 2G (standard secp256k1 doubling), chunked to avoid long-literal tampering
TWO_G_X = int("C6047F94" "41ED7D6D" "3045406E" "95C07CD8" "5C778E4B" "8CEF3CA7" "ABAC09B9" "5C709EE5", 16)
TWO_G_Y = int("1AE168FE" "A63DC339" "A3C58419" "466CEAEE" "F7F63265" "3266D0E1" "236431A9" "50CFE52A", 16)


def test_curve_constants_self_check():
    assert S.P == 2 ** 256 - 2 ** 32 - 977
    assert (S.GY * S.GY - S.GX ** 3 - 7) % S.P == 0


def test_public_key_priv_one_is_generator():
    assert S.public_key(bytes(31) + b"\x01") == G_UNCOMPRESSED


def test_public_key_priv_two_is_doubled_generator():
    expected = bytes([4]) + TWO_G_X.to_bytes(32, "big") + TWO_G_Y.to_bytes(32, "big")
    assert S.public_key(bytes(31) + b"\x02") == expected


def test_compressed_public_key_prefix():
    pub = S.public_key(bytes(31) + b"\x01", compressed=True)
    assert len(pub) == 33 and pub[0] in (2, 3)
    assert pub[1:] == S.GX.to_bytes(32, "big")


@pytest.mark.parametrize("seed", [1, 2, 7, 42, 123456789])
def test_sign_verify_roundtrip(seed):
    priv = hashlib.sha256(str(seed).encode()).digest()
    digest = hashlib.sha256(b"message" + str(seed).encode()).digest()
    sig = S.sign(digest, priv)
    assert S.verify(digest, sig, S.public_key(priv))
    assert not S.verify(hashlib.sha256(b"other").digest(), sig, S.public_key(priv))


def test_sign_is_deterministic_and_low_s():
    priv = hashlib.sha256(b"key").digest()
    digest = hashlib.sha256(b"msg").digest()
    a, b = S.sign(digest, priv), S.sign(digest, priv)
    assert a == b
    assert a[1] <= S.N // 2


def test_invalid_inputs_raise():
    with pytest.raises(ValueError):
        S.public_key(b"short")
    with pytest.raises(ValueError):
        S.sign(b"short", bytes(32))
    with pytest.raises(ValueError):
        S.public_key(bytes(32))  # zero private key


def test_device_signature_verifies():
    user_id, app_id = "1234567890", "5dde4e1bdf9e4966b387ba58f4b3fdc3"
    device_id, sig_hex, pub_hex = S.device_signature(user_id, app_id)
    assert device_id == hashlib.sha256(user_id.encode()).hexdigest()
    assert len(bytes.fromhex(sig_hex)) == 64 and len(bytes.fromhex(pub_hex)) == 65
    message = f"{app_id}:{device_id}:{user_id}:0"
    r = int.from_bytes(bytes.fromhex(sig_hex)[:32], "big")
    s = int.from_bytes(bytes.fromhex(sig_hex)[32:], "big")
    assert S.verify(hashlib.sha256(message.encode()).digest(), (r, s), bytes.fromhex(pub_hex))
    again = S.device_signature(user_id, app_id)
    assert again == (device_id, sig_hex, pub_hex)  # deterministic