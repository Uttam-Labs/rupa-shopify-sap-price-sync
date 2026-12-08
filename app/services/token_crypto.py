import base64
import hashlib

from cryptography.fernet import Fernet

from app.core.config import settings


def _fernet() -> Fernet:
    if len(settings.app_secret_key) < 32:
        raise RuntimeError("APP_SECRET_KEY must be set to a random value of at least 32 characters.")
    key = base64.urlsafe_b64encode(hashlib.sha256(settings.app_secret_key.encode("utf-8")).digest())
    return Fernet(key)


def encrypt_token(token: str) -> str:
    return _fernet().encrypt(token.encode("utf-8")).decode("ascii")


def decrypt_token(token: str) -> str:
    return _fernet().decrypt(token.encode("ascii")).decode("utf-8")
