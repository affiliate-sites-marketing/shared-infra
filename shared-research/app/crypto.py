import base64
import hashlib
import hmac
import os
from cryptography.hazmat.primitives.ciphers.aead import AESGCM


def _derive_key(secret: str) -> bytes:
    return hashlib.sha256(secret.encode("utf-8")).digest()


def encrypt_aes_gcm(plaintext: str, secret: str) -> str:
    if not plaintext:
        return ""
    iv = os.urandom(12)
    aesgcm = AESGCM(_derive_key(secret))
    ct = aesgcm.encrypt(iv, plaintext.encode("utf-8"), None)
    return base64.b64encode(iv + ct).decode("ascii")


def decrypt_aes_gcm(b64_cipher: str, secret: str) -> str:
    if not b64_cipher:
        return ""
    raw = base64.b64decode(b64_cipher)
    iv, ct = raw[:12], raw[12:]
    aesgcm = AESGCM(_derive_key(secret))
    return aesgcm.decrypt(iv, ct, None).decode("utf-8")


def sign_callback_hmac(payload_bytes: bytes, secret: str) -> str:
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
