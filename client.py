"""Signed requests to the hub. Used by the agents, the attacks and the desktop app."""
import json
import os
import secrets
import time
from urllib.parse import urlsplit

import httpx
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from hub.identity import agent_id, new_key, public_hex, sign


class HubError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class HubClient:
    def __init__(self, url: str, key: Ed25519PrivateKey, http: httpx.Client | None = None):
        self.url, self.key = url.rstrip("/"), key
        self.agent = agent_id(public_hex(key))
        # A system proxy must not get in the way of a hub on this computer.
        local = urlsplit(url).hostname in ("localhost", "127.0.0.1")
        # The long timeout is because a scan runs several checks before it replies.
        self.http = http or httpx.Client(timeout=300, trust_env=not local)

    def register(self, owner_token: str, name: str, skills, actions, spend_limit) -> str:
        body = {"name": name, "public_hex": public_hex(self.key), "skills": list(skills),
                "actions": list(actions), "spend_limit": spend_limit}
        return self._send("POST", "/agents", body, {"Authorization": f"Bearer {owner_token}"})["id"]

    def call(self, method: str, path: str, body: dict | None = None) -> dict:
        return self._send(method, path, body, {})

    def _send(self, method: str, path: str, body: dict | None, headers: dict) -> dict:
        content = b"" if body is None else json.dumps(body).encode()
        if content:
            headers["Content-Type"] = "application/json"
        try:
            request = self.http.build_request(method, self.url + path, content=content, headers=headers)
            now, nonce = int(time.time()), secrets.token_hex(16)
            signed_path = request.url.raw_path.decode("ascii")  # includes the query string
            request.headers.update({
                "X-Agent": self.agent, "X-Time": str(now), "X-Nonce": nonce,
                "X-Signature": sign(self.key, self.agent, request.method, signed_path, now, nonce, content)})
            reply = self.http.send(request)
        except httpx.HTTPError as error:
            raise HubError("unreachable", f"Could not reach the hub: {error}") from None
        try:
            data = reply.json()
            if reply.is_success:
                return data
            raise HubError(data["code"], data["message"])
        except (ValueError, KeyError, TypeError):
            raise HubError("bad_reply", f"The hub sent an unexpected reply ({reply.status_code})") from None


def load_or_create_key(path: str) -> Ed25519PrivateKey:
    try:
        with open(path, encoding="ascii") as file:
            return Ed25519PrivateKey.from_private_bytes(bytes.fromhex(file.read()))
    except FileNotFoundError:
        pass
    key = new_key()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
        file.write(key.private_bytes_raw().hex())
    return key
