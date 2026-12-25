import base64
import gzip
import hashlib
import hmac

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


def decrypt_field(value: str, key: bytes) -> str:
    raw = base64.b64decode(value, validate=True)
    iv = raw[:16]
    ciphertext = raw[16:-32]
    mac = raw[-32:]
    expected = hmac.new(key, iv + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(mac, expected):
        raise ValueError("hmac mismatch")
    decryptor = Cipher(algorithms.AES(key), modes.CBC(iv)).decryptor()
    padded = decryptor.update(ciphertext) + decryptor.finalize()
    padding = padded[-1]
    plaintext = padded[:-padding]
    return gzip.decompress(plaintext).decode("utf-8")
