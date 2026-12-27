"""Agent keys and request signatures."""
import hashlib
import json

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey


def new_key() -> Ed25519PrivateKey:
    return Ed25519PrivateKey.generate()


def public_hex(key: Ed25519PrivateKey) -> str:
    return key.public_key().public_bytes_raw().hex()


def agent_id(public_hex: str) -> str:
    return hashlib.sha256(public_hex.encode()).hexdigest()[:16]


def signed_text(agent: str, method: str, path: str, time: int, nonce: str, body: bytes) -> bytes:
    # JSON keeps the fields apart, so text cannot be moved from one field into the next.
    return json.dumps([agent, method, path, time, nonce, hashlib.sha256(body).hexdigest()]).encode()


def sign(key, agent, method, path, time, nonce, body) -> str:
    return key.sign(signed_text(agent, method, path, time, nonce, body)).hex()


def verify(public_hex: str, signature: str, text: bytes) -> bool:
    try:
        key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_hex))
        key.verify(bytes.fromhex(signature), text)
        return True
    except Exception:  # bad hex, wrong length, wrong type or wrong signature: all mean "not verified"
        return False
