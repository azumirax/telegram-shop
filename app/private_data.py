"""رمزگذاری محتوای خصوصی با کلید مستقل از اثر یکتایی شماره."""

import re
import secrets

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from pydantic import SecretStr


def _context(purpose: str, user_id: int) -> bytes:
    if not purpose or type(user_id) is not int or not 0 < user_id < 2**52:
        raise ValueError("Invalid private data context")
    return f"telegram-shop:v1:{user_id}:{purpose}".encode()


class PrivateData:
    def __init__(self, key: SecretStr):
        if not re.fullmatch(r"[a-fA-F0-9]{64}", key.get_secret_value()):
            raise ValueError("Invalid data encryption key")
        self._cipher = AESGCM(bytes.fromhex(key.get_secret_value()))

    def encrypt(self, plaintext: str, *, purpose: str, user_id: int) -> bytes:
        return self.encrypt_bytes(plaintext.encode(), purpose=purpose, user_id=user_id)

    def encrypt_bytes(self, plaintext: bytes, *, purpose: str, user_id: int) -> bytes:
        nonce = secrets.token_bytes(12)
        return nonce + self._cipher.encrypt(
            nonce, plaintext, _context(purpose, user_id)
        )

    def decrypt(self, ciphertext: bytes, *, purpose: str, user_id: int) -> str:
        raw = self.decrypt_bytes(ciphertext, purpose=purpose, user_id=user_id)
        try:
            return raw.decode()
        except UnicodeDecodeError:
            raise ValueError("Invalid encrypted data") from None

    def decrypt_bytes(self, ciphertext: bytes, *, purpose: str, user_id: int) -> bytes:
        context = _context(purpose, user_id)
        try:
            return self._cipher.decrypt(ciphertext[:12], ciphertext[12:], context)
        except (InvalidTag, ValueError):
            raise ValueError("Invalid encrypted data") from None
