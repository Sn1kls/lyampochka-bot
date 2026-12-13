"""The backup file format: MAGIC + salt + Fernet token, keyed by scrypt from a password.

The token holds the zlib-compressed database; in files marked OLD_MAGIC, the database as is.
"""

import base64
import os
import zlib

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"PWB2"
OLD_MAGIC = b"PWB1"
SALT_SIZE = 16
# 2**16 needs ~64 MB for a moment once a day and keeps offline guessing slow if the password is weak.
SCRYPT_COST = 2**16


def _key(password: str, salt: bytes) -> bytes:
    raw = Scrypt(salt=salt, length=32, n=SCRYPT_COST, r=8, p=1).derive(password.encode())
    return base64.urlsafe_b64encode(raw)


def encrypt(content: bytes, password: str) -> bytes:
    """Fernet authenticates, so a wrong password or a changed byte fails to decrypt.

    Compressed first: Telegram takes 50 MB from a bot, and Fernet's base64 adds a third.
    """
    salt = os.urandom(SALT_SIZE)
    return MAGIC + salt + Fernet(_key(password, salt)).encrypt(zlib.compress(content))


def decrypt(blob: bytes, password: str) -> bytes:
    magic, salted = blob[: len(MAGIC)], blob[len(MAGIC) :]
    if magic not in (MAGIC, OLD_MAGIC):
        raise ValueError("not a poweron backup")
    content = Fernet(_key(password, salted[:SALT_SIZE])).decrypt(salted[SALT_SIZE:])
    return zlib.decompress(content) if magic == MAGIC else content
