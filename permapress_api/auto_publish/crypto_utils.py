"""Encrypt automation session key material at rest."""

from __future__ import annotations

import base64
import hashlib

from cryptography.fernet import Fernet
from django.conf import settings


def _fernet() -> Fernet:
    raw = settings.AUTOMATION_KEY_SECRET or ""
    if not raw.strip():
        # Fall back to Django SECRET_KEY so local/test still works; production
        # should set AUTOMATION_KEY_SECRET explicitly.
        raw = str(settings.SECRET_KEY)
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt_private_key(private_key_hex: str) -> str:
    token = _fernet().encrypt(private_key_hex.encode("utf-8"))
    return token.decode("ascii")


def decrypt_private_key(ciphertext: str) -> str:
    return _fernet().decrypt(ciphertext.encode("ascii")).decode("utf-8")
