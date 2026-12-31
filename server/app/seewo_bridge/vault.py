"""At-rest protection for the stored session (token + cookies).

The Python standard library has no AES, and this service deliberately takes no
third-party packages so the Docker image builds without a package index.  The
sealed blob therefore uses a construction that only needs hashlib/hmac:

* keys: two independent 256-bit keys (stream, mac) derived from the master key
  with HKDF-SHA256;
* encryption: HMAC-SHA256 used as a PRF in counter mode (keystream block i =
  HMAC(stream_key, nonce || i), XOR-ed with the plaintext) with a fresh random
  128-bit nonce for every write;
* integrity: HMAC-SHA256 tag over magic || nonce || ciphertext, verified with a
  constant-time comparison before anything is decrypted (encrypt-then-MAC).

This is not a substitute for full-disk encryption; it keeps a copied volume or
backup from containing the token in clear text when the key is supplied
separately (see SESSION_KEY).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import tempfile

MAGIC = b"SBSEAL1"
NONCE_BYTES = 16
TAG_BYTES = 32
BLOCK_BYTES = 32  # SHA-256 output size
_HKDF_SALT = b"seewo-bridge/v1"
_INFO_STREAM = b"session encryption: stream key"
_INFO_MAC = b"session encryption: mac key"


class SealError(ValueError):
    """The sealed blob is malformed, was written with another key, or was tampered with."""


def hkdf_sha256(ikm: bytes, salt: bytes, info: bytes, length: int) -> bytes:
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    output = b""
    block = b""
    counter = 1
    while len(output) < length:
        block = hmac.new(prk, block + info + bytes([counter]), hashlib.sha256).digest()
        output += block
        counter += 1
    return output[:length]


def derive_keys(master: bytes) -> tuple[bytes, bytes]:
    return (
        hkdf_sha256(master, _HKDF_SALT, _INFO_STREAM, 32),
        hkdf_sha256(master, _HKDF_SALT, _INFO_MAC, 32),
    )


def generate_key() -> bytes:
    return secrets.token_bytes(32)


def _keystream(stream_key: bytes, nonce: bytes, length: int) -> bytes:
    out = bytearray()
    for counter in range((length + BLOCK_BYTES - 1) // BLOCK_BYTES):
        out += hmac.new(stream_key, nonce + counter.to_bytes(4, "big"), hashlib.sha256).digest()
    return bytes(out[:length])


def _xor(data: bytes, keystream: bytes) -> bytes:
    return bytes(a ^ b for a, b in zip(data, keystream))


def seal(master: bytes, plaintext: bytes) -> bytes:
    stream_key, mac_key = derive_keys(master)
    nonce = os.urandom(NONCE_BYTES)
    ciphertext = _xor(plaintext, _keystream(stream_key, nonce, len(plaintext)))
    tag = hmac.new(mac_key, MAGIC + nonce + ciphertext, hashlib.sha256).digest()
    return MAGIC + nonce + ciphertext + tag


def unseal(master: bytes, blob: bytes) -> bytes:
    if not blob.startswith(MAGIC):
        raise SealError("unknown sealed-blob header")
    body = blob[len(MAGIC):]
    if len(body) < NONCE_BYTES + TAG_BYTES:
        raise SealError("sealed blob is truncated")
    nonce = body[:NONCE_BYTES]
    ciphertext = body[NONCE_BYTES:-TAG_BYTES]
    tag = body[-TAG_BYTES:]
    stream_key, mac_key = derive_keys(master)
    expected = hmac.new(mac_key, MAGIC + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise SealError("authentication failed (wrong key or tampered data)")
    return _xor(ciphertext, _keystream(stream_key, nonce, len(ciphertext)))


def seal_json(master: bytes, payload) -> bytes:
    return seal(master, json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def unseal_json(master: bytes, blob: bytes):
    return json.loads(unseal(master, blob).decode("utf-8"))


def read_bytes(path: str) -> bytes | None:
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except FileNotFoundError:
        return None


def write_private(path: str, data: bytes) -> None:
    """Atomically write a file that only the current user may read."""
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(prefix=".tmp-", dir=directory)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
