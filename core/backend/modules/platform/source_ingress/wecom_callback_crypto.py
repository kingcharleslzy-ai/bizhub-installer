from __future__ import annotations

import base64
import hashlib
import secrets
import struct
import re

from backend.kernel.identity.public import constant_time_text_equal

from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes


class WeComCallbackError(ValueError):
    pass


def callback_signature(token: str, timestamp: str, nonce: str, encrypted: str) -> str:
    raw = "".join(sorted([token, timestamp, nonce, encrypted]))
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()


def verify_callback_signature(
    *,
    token: str,
    timestamp: str,
    nonce: str,
    encrypted: str,
    msg_signature: str,
) -> None:
    if not re.fullmatch(r"[0-9a-f]{40}", msg_signature or ""):
        raise WeComCallbackError("invalid callback signature")
    expected = callback_signature(token, timestamp, nonce, encrypted)
    if not constant_time_text_equal(msg_signature, expected):
        raise WeComCallbackError("invalid callback signature")


def _aes_key(encoding_aes_key: str) -> bytes:
    key_text = str(encoding_aes_key or "").strip()
    if len(key_text) != 43:
        raise WeComCallbackError("invalid EncodingAESKey length")
    try:
        key = base64.b64decode(key_text + "=", validate=True)
    except Exception as exc:
        raise WeComCallbackError("invalid EncodingAESKey") from exc
    if len(key) != 32:
        raise WeComCallbackError("invalid AES key length")
    return key


def _unpad_pkcs7(data: bytes) -> bytes:
    if not data:
        raise WeComCallbackError("empty decrypted payload")
    pad = data[-1]
    if pad < 1 or pad > 32 or pad > len(data):
        raise WeComCallbackError("invalid padding")
    if data[-pad:] != bytes([pad]) * pad:
        raise WeComCallbackError("invalid padding bytes")
    return data[:-pad]


def _pad_pkcs7(data: bytes) -> bytes:
    block_size = 32
    pad = block_size - (len(data) % block_size)
    return data + bytes([pad]) * pad


def decrypt_callback_payload(
    *,
    encoding_aes_key: str,
    encrypted: str,
    expected_receive_id: str = "",
) -> str:
    key = _aes_key(encoding_aes_key)
    try:
        encrypted_bytes = base64.b64decode(encrypted, validate=True)
    except Exception as exc:
        raise WeComCallbackError("invalid encrypted payload") from exc

    decryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).decryptor()
    padded = decryptor.update(encrypted_bytes) + decryptor.finalize()
    plain = _unpad_pkcs7(padded)
    if len(plain) < 20:
        raise WeComCallbackError("decrypted payload too short")

    message_length = struct.unpack("!I", plain[16:20])[0]
    message_start = 20
    message_end = message_start + message_length
    if message_end > len(plain):
        raise WeComCallbackError("invalid message length")

    message = plain[message_start:message_end]
    receive_id = plain[message_end:].decode("utf-8", errors="replace")
    if expected_receive_id and receive_id != expected_receive_id:
        raise WeComCallbackError("unexpected receive id")
    return message.decode("utf-8")


def encrypt_callback_payload(
    *,
    encoding_aes_key: str,
    message: str,
    receive_id: str = "",
    random_prefix: bytes | None = None,
) -> str:
    """Test helper for WeCom-compatible callback payloads."""
    key = _aes_key(encoding_aes_key)
    message_bytes = message.encode("utf-8")
    prefix = random_prefix or secrets.token_bytes(16)
    if len(prefix) != 16:
        raise ValueError("random_prefix must be 16 bytes")
    plain = prefix + struct.pack("!I", len(message_bytes)) + message_bytes + receive_id.encode("utf-8")
    encryptor = Cipher(algorithms.AES(key), modes.CBC(key[:16])).encryptor()
    encrypted = encryptor.update(_pad_pkcs7(plain)) + encryptor.finalize()
    return base64.b64encode(encrypted).decode("ascii")
