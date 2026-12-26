"""Encryption for payment-provider secrets an administrator saves in the admin.

API keys entered through the admin live in the database, which gets backed up,
copied to laptops, and restored in places .env files never go. Encrypting them
means a database dump on its own doesn't leak a key that can move money.

The key comes from ``PROVIDER_CONFIG_KEY`` when set, otherwise it is derived
from ``SECRET_KEY``. Rotating whichever one is in use makes saved secrets
unreadable. They decrypt to "" (and say so in the log), so an administrator
re-enters them; nothing crashes.
"""
import base64
import hashlib
import logging

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings

logger = logging.getLogger("ripple")

_CONTEXT = b"ripple:provider-config:v1:"


def _fernet():
    material = (getattr(settings, "PROVIDER_CONFIG_KEY", "") or settings.SECRET_KEY)
    digest = hashlib.sha256(_CONTEXT + material.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(digest))


def encrypt(value):
    if not value:
        return ""
    return _fernet().encrypt(value.encode()).decode()


def decrypt(token):
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        logger.error(
            "A saved payment-provider secret can't be decrypted. Was SECRET_KEY or "
            "PROVIDER_CONFIG_KEY changed? Re-enter it in the admin.")
        return ""


def mask(value, keep=4):
    """`gbsk_••••••3f9a`: enough to recognise a key, not enough to use it."""
    if not value:
        return ""
    prefix = value[:5] if value[:5] in ("gbsk_", "gbpk_") else ""
    return f"{prefix}••••••{value[-keep:]}"
