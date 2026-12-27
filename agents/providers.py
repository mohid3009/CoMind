"""List models and ask one, for Claude and for services that use OpenAI's API format.

Errors become ProviderError in plain words. A service's own message is never passed on: it can echo the key.
"""
import json
import os
from pathlib import Path
from typing import Protocol, TypeVar
from urllib.parse import urlsplit

import anthropic
import httpx
from pydantic import BaseModel

ENV_FILE = Path(__file__).parent.parent / ".env"
T = TypeVar("T", bound=BaseModel)


class ProviderError(Exception):
    def __init__(self, message: str, temporary: bool = False, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.temporary = temporary  # busy or unreachable, so worth another try
        self.status = status


class Provider(Protocol):
    def models(self) -> list[str]: ...
    def ask(self, model: str, system: str, prompt: str, schema: type[T]) -> T: ...


def api_key() -> str:
    """ANTHROPIC_API_KEY from the environment, else from the git-ignored .env file."""
    key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not key and ENV_FILE.exists():
        data = ENV_FILE.read_bytes()
        # Windows PowerShell writes UTF-16 by default.
        text = data.decode("utf-16" if data[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8-sig", "replace")
        for line in text.splitlines():
            name, _, value = line.strip().removeprefix("export ").partition("=")
            if name.strip() == "ANTHROPIC_API_KEY":
                key = value.strip().strip("\"'")
    if not key:
        raise ProviderError("No API key: set ANTHROPIC_API_KEY in the environment or in the .env file")
    return key


def _plain(status: int, out_of_credit: bool = False) -> ProviderError:
    temporary = False
    if status == 402 or out_of_credit:
        words = "The AI account is out of credit"
    elif status in (401, 403):
        words = "The API key was refused: it is wrong, revoked or not allowed to do this"
    elif status == 404:
        words = "The AI service has no such model (or the address is wrong)"
    elif status == 429 or status >= 500:
        temporary = True
        words = "The AI service is busy or over its limit: try again later"
    else:
        words = f"The AI service refused the request (error {status})"
    return ProviderError(words, temporary, status)


class Claude:
    def __init__(self, key: str, base_url: str | None = None):
        # Never ANTHROPIC_BASE_URL: the key must not go wherever the environment happens to point.
        self.client = anthropic.Anthropic(api_key=key, base_url=base_url or "https://api.anthropic.com")

    def _call(self, make):
        try:
            return make()
        except anthropic.APIStatusError as error:
            raise _plain(error.status_code, "credit balance" in str(error.body)) from None
        except anthropic.APIError:
            raise ProviderError("Could not reach the AI service", temporary=True) from None
        except ValueError:  # a reply that does not fit the schema, or a key that can't be sent
            raise ProviderError("The AI service's reply could not be read") from None

    def models(self) -> list[str]:
        return self._call(lambda: [model.id for model in self.client.models.list()])

    def ask(self, model: str, system: str, prompt: str, schema: type[T]) -> T:
        reply = self._call(lambda: self.client.messages.parse(
            model=model, max_tokens=16000, system=system,
            messages=[{"role": "user", "content": prompt}], output_format=schema))
        self.model_used = reply.model
        if reply.stop_reason != "end_turn" or reply.parsed_output is None:
            raise ProviderError(f"The model did not finish its answer ({reply.stop_reason})")
        return reply.parsed_output


def _local(host: str | None) -> bool:
    return host in ("localhost", "127.0.0.1", "::1")


class OpenAIFormat:
    def __init__(self, key: str, base_url: str | None):
        invalid = ProviderError("The key or service address is not valid")
        if key and not (key.isascii() and key.isprintable()):
            raise invalid
        try:
            address = urlsplit(base_url or "")
            address.port  # raises for a port that is not a number up to 65535
            host, local = address.hostname, _local(address.hostname)
            if not host or not (address.scheme == "https" or (address.scheme == "http" and local)):
                raise ProviderError("The service address must use HTTPS unless it is on this computer")
            if not key and not local:
                raise ProviderError("This service needs an API key")
            headers = {"Authorization": f"Bearer {key}"} if key else {}
            # A local model on a small computer can take minutes to load and answer.
            # No proxy for this computer's own services: a system proxy can't reach them.
            self.http = httpx.Client(base_url=base_url.rstrip("/"), headers=headers, timeout=600,
                                     trust_env=not local)
        except (ValueError, httpx.InvalidURL):
            raise invalid from None

    def _request(self, method: str, path: str, **body) -> dict:
        try:
            reply = self.http.request(method, path, **body)
            if not reply.is_success:
                raise _plain(reply.status_code, "insufficient_quota" in reply.text)
            return reply.json()
        except httpx.HTTPError:
            raise ProviderError("Could not reach the AI service", temporary=True) from None
        except ValueError:
            raise ProviderError("The AI service's reply could not be read") from None

    def models(self) -> list[str]:
        try:
            return sorted(model["id"] for model in self._request("GET", "/models")["data"])
        except (KeyError, TypeError):
            raise ProviderError("The service's list of models could not be read") from None

    def ask(self, model: str, system: str, prompt: str, schema: type[T]) -> T:
        shape = schema.model_json_schema()
        system += "\nReply with only a JSON object that matches this schema:\n" + json.dumps(shape)
        body = {"model": model, "temperature": 0,
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                "response_format": {"type": "json_schema",
                                    "json_schema": {"name": schema.__name__, "schema": shape}}}
        tries = 0
        while tries < 2:
            try:
                reply = self._request("POST", "/chat/completions", json=body)
            except ProviderError as error:
                if error.status != 400 or "response_format" not in body:
                    raise
                del body["response_format"]  # the service doesn't support it: the prompt alone has to do
                continue
            tries += 1
            try:
                self.model_used = reply.get("model") or model
                text = reply["choices"][0]["message"]["content"]
                # Some models wrap the JSON in a code fence or add a sentence around it.
                return schema.model_validate_json(text[text.find("{"):text.rfind("}") + 1])
            except (KeyError, IndexError, TypeError, AttributeError, ValueError):
                pass
        raise ProviderError("The model did not answer in the expected form")


def provider_name(kind: str, base_url: str | None) -> str:
    """What recordings and the demo call the service: claude, ollama or openai_format."""
    if kind == "openai_format":
        address = urlsplit(base_url or "")
        if _local(address.hostname) and address.port == 11434:
            return "ollama"
    return kind


def connect(kind: str, api_key: str, base_url: str | None = None) -> Provider:
    if kind == "claude":
        return Claude(api_key, base_url)
    if kind == "openai_format":
        return OpenAIFormat(api_key, base_url)
    raise ProviderError(f"Unknown kind of AI service: {kind}")
