import base64
import binascii
import gzip
import shutil
import subprocess
import sys

import pytest

from helpers import decrypt_field
from pushover_plugin.crypto import (
    E2EEKeyError,
    E2EEUnavailableError,
    crypto_available,
    encrypt_field,
    parse_key,
)


KEY_HEX = "00112233445566778899aabbccddeeff" * 2


def test_round_trip():
    key = parse_key(KEY_HEX)
    for plaintext in ("", "hello", "x" * 5000, "gr\u00fc\u00dfe \u4f60\u597d"):
        assert decrypt_field(encrypt_field(plaintext, key), key) == plaintext


def test_layout():
    value = encrypt_field("hello", parse_key(KEY_HEX))
    decoded = base64.b64decode(value, validate=True)
    assert len(decoded) == 16 + len(decoded[16:-32]) + 32
    assert len(decoded[16:-32]) >= 16
    assert len(decoded[16:-32]) % 16 == 0


def test_fresh_iv():
    key = parse_key(KEY_HEX)
    assert encrypt_field("hello", key) != encrypt_field("hello", key)


def test_tamper_detected():
    key = parse_key(KEY_HEX)
    decoded = bytearray(base64.b64decode(encrypt_field("hello", key)))
    decoded[20] ^= 1
    with pytest.raises(ValueError):
        decrypt_field(base64.b64encode(decoded).decode("ascii"), key)


def test_wrong_key_detected():
    value = encrypt_field("hello", parse_key(KEY_HEX))
    wrong_key = bytes.fromhex("ff" * 32)
    with pytest.raises(ValueError):
        decrypt_field(value, wrong_key)


def test_parse_key_accepts():
    assert parse_key(KEY_HEX) == bytes.fromhex(KEY_HEX)
    assert parse_key(f"  {KEY_HEX.upper()}  ") == bytes.fromhex(KEY_HEX)


def test_parse_key_rejects():
    for value in ("", "a" * 63, "a" * 65, "a" * 63 + "g"):
        with pytest.raises(E2EEKeyError) as error:
            parse_key(value)
        assert str(error.value) == "E2EE key must be 64 hexadecimal characters"


@pytest.mark.parametrize("key", (b"x" * 31, b"x" * 33))
def test_encrypt_field_rejects_wrong_key_lengths(key):
    with pytest.raises(E2EEKeyError):
        encrypt_field("hello", key)


def test_openssl_decrypts():
    if shutil.which("openssl") is None:
        pytest.skip("openssl not installed")
    key = parse_key(KEY_HEX)
    value = encrypt_field("hello", key)
    decoded = base64.b64decode(value)
    iv = decoded[:16]
    ciphertext = decoded[16:-32]
    result = subprocess.run(
        [
            "openssl",
            "enc",
            "-d",
            "-aes-256-cbc",
            "-K",
            KEY_HEX,
            "-iv",
            binascii.hexlify(iv).decode("ascii"),
        ],
        input=ciphertext,
        capture_output=True,
        check=True,
    )
    assert result.stderr == b""
    assert gzip.decompress(result.stdout).decode("utf-8") == "hello"


def test_missing_cryptography(monkeypatch):
    monkeypatch.setitem(sys.modules, "cryptography", None)
    for name in (
        "cryptography.hazmat",
        "cryptography.hazmat.primitives",
        "cryptography.hazmat.primitives.ciphers",
        "cryptography.hazmat.primitives.ciphers.algorithms",
        "cryptography.hazmat.primitives.ciphers.modes",
        "cryptography.hazmat.primitives.padding",
    ):
        monkeypatch.setitem(sys.modules, name, None)
    assert crypto_available() is False
    with pytest.raises(E2EEUnavailableError):
        encrypt_field("hello", parse_key(KEY_HEX))
