import base64
import os

import pytest

from datasafe.quickxor import QuickXorHash, normalize_quickxor, reference_quickxor

SIZES = [0, 1, 2, 11, 19, 20, 21, 159, 160, 161, 319, 320, 321, 1000, 4097, 65_537]


def test_empty_hash_is_all_zero():
    assert QuickXorHash().b64digest() == "AAAAAAAAAAAAAAAAAAAAAAAAAAA="


@pytest.mark.parametrize("n", SIZES)
def test_fast_matches_reference_spec(n):
    data = os.urandom(n)
    assert QuickXorHash(data).digest() == reference_quickxor(data)


@pytest.mark.parametrize("chunks", [[1], [7, 3], [159, 1, 160], [300, 1, 4096], [13]])
def test_chunking_does_not_change_digest(chunks):
    data = os.urandom(20_000)
    h, i = QuickXorHash(), 0
    while i < len(data):
        for c in chunks:
            h.update(data[i : i + c])
            i += c
    assert h.digest() == reference_quickxor(data)


def test_known_value_single_byte():
    # byte 0x01 at offset 0 sets bit 0; length 1 is xored into byte 12
    expected = bytes([1] + [0] * 11 + [1] + [0] * 7)
    assert QuickXorHash(b"\x01").digest() == expected


@pytest.mark.parametrize("n", [0, 1, 160, 12_345, 1_000_000])
def test_matches_microsoft_c_implementation(n):
    qx = pytest.importorskip("quickxorhash")
    data = os.urandom(n)
    ref = qx.quickxorhash()
    ref.update(data)
    assert QuickXorHash(data).digest() == ref.digest()


def test_normalize_accepts_hex_and_base64():
    d = QuickXorHash(b"hello world").digest()
    assert normalize_quickxor(d.hex().upper()) == d.hex()
    assert normalize_quickxor(base64.b64encode(d).decode()) == d.hex()


def test_copy_is_independent():
    h = QuickXorHash(b"abc")
    c = h.copy()
    c.update(b"def")
    assert h.digest() == reference_quickxor(b"abc")
    assert c.digest() == reference_quickxor(b"abcdef")
