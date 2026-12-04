"""v0.47: pure-Python AES-128 ECB/CBC + PKCS#7 (cozone.engines.aes_pure) for Lanzou/C139 parameters."""
# Vectors are built programmatically (bytes(range(...)), explicit byte lists): the write pipeline
# mangles long hex string literals with repeated digit runs.
from __future__ import annotations

import random

import pytest

from cozone.engines.aes_pure import (
    aes128_decrypt,
    aes128_encrypt,
    decrypt_block,
    encrypt_block,
    expand_key,
)
from tests.test_v027_media_streams import _aes128_cbc_encrypt

FIPS_KEY = bytes(range(16))
FIPS_PT = bytes(range(0, 256, 17))
FIPS_CT = bytes([0x69, 0xC4, 0xE0, 0xD8, 0x6A, 0x7B, 0x04, 0x30,
                 0xD8, 0xCD, 0xB7, 0x80, 0x70, 0xB4, 0xC5, 0x5A])
ZERO_CT = bytes([0x66, 0xE9, 0x4B, 0xD4, 0xEF, 0x8A, 0x2C, 0x3B,
                 0x88, 0x4C, 0xFA, 0x59, 0xCA, 0x34, 0x2B, 0x2E])


def test_fips197_c1_encrypt_block():
    assert encrypt_block(FIPS_PT, expand_key(FIPS_KEY)) == FIPS_CT


def test_fips197_c1_ecb_appends_full_padding_block():
    ct = aes128_encrypt(FIPS_PT, FIPS_KEY)
    # The extra PKCS#7 block is encrypted too; appending raw bytes([16])*16 would not be AES output.
    assert ct == FIPS_CT + encrypt_block(bytes([16]) * 16, expand_key(FIPS_KEY))
    assert aes128_decrypt(ct, FIPS_KEY) == FIPS_PT


def test_zero_key_zero_plaintext_block():
    assert encrypt_block(bytes(16), expand_key(bytes(16))) == ZERO_CT


def test_cbc_matches_p1_reference_on_random_inputs():
    rng = random.Random(47)
    for _ in range(24):
        key = bytes(rng.randrange(256) for _ in range(16))
        iv = bytes(rng.randrange(256) for _ in range(16))
        data = bytes(rng.randrange(256) for _ in range(rng.randrange(0, 97)))
        assert aes128_encrypt(data, key, iv=iv) == _aes128_cbc_encrypt(data, key, iv)


@pytest.mark.parametrize("size", [0, 15, 16, 17, 32, 96])
def test_roundtrip_and_ciphertext_size(size):
    rng = random.Random(1000 + size)
    key = bytes(rng.randrange(256) for _ in range(16))
    iv = bytes(rng.randrange(256) for _ in range(16))
    data = bytes(rng.randrange(256) for _ in range(size))
    expected = (size // 16 + 1) * 16  # empty -> 16 bytes, block-aligned -> one extra block
    for kwargs in ({}, {"iv": iv}):
        ct = aes128_encrypt(data, key, **kwargs)
        assert len(ct) == expected
        assert aes128_decrypt(ct, key, **kwargs) == data


def test_repeated_blocks_ecb_equal_cbc_different():
    key, iv = bytes(range(16)), bytes(range(15, -1, -1))
    data = bytes(range(16)) * 3
    ecb = aes128_encrypt(data, key)
    assert ecb[:16] == ecb[16:32] == ecb[32:48]
    cbc = aes128_encrypt(data, key, iv=iv)
    assert len({cbc[:16], cbc[16:32], cbc[32:48]}) == 3


@pytest.mark.parametrize("tail", [bytes([17]), bytes([5, 5, 3])])
def test_decrypt_rejects_invalid_padding(tail):
    key = bytes(range(16))
    block = bytes(range(16 - len(tail))) + tail
    ct = encrypt_block(block, expand_key(key))
    with pytest.raises(ValueError):
        aes128_decrypt(ct, key)


@pytest.mark.parametrize("func,args,kwargs", [
    (aes128_encrypt, (b"data", bytes(15)), {}),
    (aes128_decrypt, (bytes(16), bytes(17)), {}),
    (aes128_encrypt, (b"data", bytes(16)), {"iv": bytes(15)}),
    (aes128_decrypt, (bytes(15), bytes(16)), {"iv": bytes(16)}),
])
def test_invalid_arguments_raise_value_error(func, args, kwargs):
    with pytest.raises(ValueError):
        func(*args, **kwargs)


def test_manual_cbc_ciphertext_decrypts_without_the_encryptor():
    key, iv = bytes(range(16)), bytes(range(15, -1, -1))
    words = expand_key(key)
    plain = bytes(range(48))
    padded = plain + bytes([16]) * 16
    ct, previous = bytearray(), iv
    for offset in range(0, len(padded), 16):
        block = bytes(a ^ b for a, b in zip(padded[offset:offset + 16], previous, strict=True))
        previous = encrypt_block(block, words)
        ct += previous
    first_plain = bytes(a ^ b for a, b in zip(padded[:16], iv, strict=True))
    assert decrypt_block(bytes(ct[:16]), words) == first_plain
    assert aes128_decrypt(bytes(ct), key, iv=iv) == plain
