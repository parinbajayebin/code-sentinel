from __future__ import annotations

import base64
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

_IV_BYTES = 12
_TAG_BYTES = 16
_VERSION = "v1"


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64u_decode(encoded: str) -> bytes:
    pad = "=" * (-len(encoded) % 4)
    return base64.urlsafe_b64decode(encoded + pad)


class SecretBox:
    """AES-256-GCM sealing compatible with @code-sentinel/db (`v1.<iv>.<tag>.<ciphertext>`)."""

    def __init__(self, base64_key: str) -> None:
        key = base64.b64decode(base64_key)
        if len(key) != 32:
            raise ValueError("FIELD_ENCRYPTION_KEY must be 32 bytes, base64-encoded")
        self._aes = AESGCM(key)

    def seal(self, plaintext: str) -> str:
        iv = os.urandom(_IV_BYTES)
        combined = self._aes.encrypt(iv, plaintext.encode("utf-8"), None)
        ciphertext, tag = combined[:-_TAG_BYTES], combined[-_TAG_BYTES:]
        return f"{_VERSION}.{_b64u_encode(iv)}.{_b64u_encode(tag)}.{_b64u_encode(ciphertext)}"

    def open(self, sealed: str) -> str:
        parts = sealed.split(".")
        if len(parts) != 4:
            raise ValueError("not a sealed value")
        version, iv_b64, tag_b64, ct_b64 = parts
        if version != _VERSION or not iv_b64 or not tag_b64:
            raise ValueError("not a sealed value")
        iv = _b64u_decode(iv_b64)
        tag = _b64u_decode(tag_b64)
        ct = _b64u_decode(ct_b64)
        if len(tag) != _TAG_BYTES:
            raise ValueError("invalid auth tag length")
        plaintext = self._aes.decrypt(iv, ct + tag, None)
        return plaintext.decode("utf-8")
