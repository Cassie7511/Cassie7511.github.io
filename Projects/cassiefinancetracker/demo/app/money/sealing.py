"""Sealing small secrets to a public key (X25519, then HKDF-SHA256 and AES-GCM): anyone can seal,
only the private key's holder can open. money/auth.py seals each account's email to the admin's
key, so only the admin can list who has accounts. `cryptography` is imported in each call, so the
web demo (which never seals) runs without it."""

from __future__ import annotations

import os

INFO = b"cassies-financetracker seal v1"


def keypair() -> tuple[bytes, bytes]:
    """A new (private, public) pair, 32 raw bytes each."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

    private = X25519PrivateKey.generate()
    raw = serialization.Encoding.Raw
    return (private.private_bytes(raw, serialization.PrivateFormat.Raw, serialization.NoEncryption()),
            private.public_key().public_bytes(raw, serialization.PublicFormat.Raw))


def _box_key(shared: bytes, ephemeral: bytes, public: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF

    return HKDF(algorithm=hashes.SHA256(), length=32, salt=ephemeral + public, info=INFO).derive(shared)


def seal(public: bytes, message: bytes) -> str:
    """`message` sealed to `public`, as hex: the ephemeral public key, the nonce, the ciphertext."""
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    from cryptography.hazmat.primitives import serialization

    ephemeral = X25519PrivateKey.generate()
    eph_public = ephemeral.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _box_key(ephemeral.exchange(X25519PublicKey.from_public_bytes(public)), eph_public, public)
    nonce = os.urandom(12)
    return (eph_public + nonce + AESGCM(key).encrypt(nonce, message, None)).hex()


def unseal(private: bytes, sealed: str) -> bytes:
    """The message seal() sealed. Raises ValueError for a wrong key or a damaged box."""
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    raw = bytes.fromhex(sealed)
    if len(raw) < 32 + 12 + 16:
        raise ValueError("Not a sealed box.")
    eph_public, nonce, body = raw[:32], raw[32:44], raw[44:]
    me = X25519PrivateKey.from_private_bytes(private)
    public = me.public_key().public_bytes(serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    key = _box_key(me.exchange(X25519PublicKey.from_public_bytes(eph_public)), eph_public, public)
    try:
        return AESGCM(key).decrypt(nonce, body, None)
    except InvalidTag as error:
        raise ValueError("Wrong key, or a damaged box.") from error
