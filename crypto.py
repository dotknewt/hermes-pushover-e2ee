import base64
import gzip
import hashlib
import hmac
import os
import re


class E2EEKeyError(ValueError):
    pass


class E2EEUnavailableError(RuntimeError):
    pass


_KEY_ERROR = "E2EE key must be 64 hexadecimal characters"


def parse_key(value: str) -> bytes:
    value = value.strip()
    if re.fullmatch(r"[0-9A-Fa-f]{64}", value) is None:
        raise E2EEKeyError(_KEY_ERROR)
    return bytes.fromhex(value)


def _crypto_primitives():
    from cryptography.hazmat.primitives import padding
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    return Cipher, algorithms, modes, padding


def crypto_available() -> bool:
    try:
        _crypto_primitives()
    except ImportError:
        return False
    return True


def encrypt_field(plaintext: str, key: bytes) -> str:
    if len(key) != 32:
        raise E2EEKeyError(_KEY_ERROR)
    try:
        Cipher, algorithms, modes, padding = _crypto_primitives()
    except ImportError:
        raise E2EEUnavailableError("cryptography is unavailable") from None

    compressed = gzip.compress(plaintext.encode("utf-8"), mtime=0)
    iv = os.urandom(16)
    padder = padding.PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(compressed) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    mac = hmac.new(key, iv + ciphertext, hashlib.sha256).digest()
    return base64.b64encode(iv + ciphertext + mac).decode("ascii")
