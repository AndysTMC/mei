"""Shared streaming POST for every adapter: one place for timeouts, size bounds, and error bodies."""

import ipaddress
import json
import os
import ssl
from collections.abc import AsyncIterator
from typing import Literal
from urllib.parse import urlsplit

import httpx

from mei.domain.constants import StreamLimits
from mei.models.base import ProviderError
from mei.models.providers.sse import SseDecoder
from mei.ops import logging as obs

MAX_RESPONSE_BYTES = StreamLimits.MAX_RESPONSE_BYTES
MAX_ERROR_BODY_BYTES = StreamLimits.MAX_ERROR_BODY_BYTES
RETRYABLE_STATUS = frozenset({408, 409, 425, 429, 500, 502, 503, 504, 529})
# Refusals that are about this one generation, not the request: Groq rejects a reply whose tool-call
# arguments aren't valid JSON or don't fit the schema. Nothing was produced, so asking again is safe.
RETRYABLE_CODES = frozenset({"tool_use_failed"})
TIMEOUT = httpx.Timeout(connect=15.0, read=60.0, write=30.0, pool=15.0)
_CREDENTIAL_HEADERS = frozenset({"authorization", "x-api-key", "x-goog-api-key", "api-key"})


async def stream_post(client: httpx.AsyncClient, url: str, body: dict, headers: dict[str, str], *,
                      label: str, framing: Literal["sse", "ndjson"] = "sse") -> AsyncIterator[str]:
    """POST `body` as JSON and yield each SSE `data:` payload (or NDJSON line) as text."""
    accept = "text/event-stream" if framing == "sse" else "application/x-ndjson"
    try:
        async with client.stream("POST", url, json=body, headers={"Accept": accept, **headers},
                                 timeout=TIMEOUT) as response:
            if response.status_code >= 400:
                raise await _http_error(label, response, headers)
            received = 0
            sse = SseDecoder()
            pending = b""
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                if received > MAX_RESPONSE_BYTES:
                    raise ProviderError(f"{label}: response exceeded {MAX_RESPONSE_BYTES} bytes")
                if framing == "sse":
                    for event in sse.feed(chunk):
                        yield event.data
                else:
                    pending += chunk
                    *lines, pending = pending.split(b"\n")
                    for line in lines:
                        if line.strip():
                            yield line.decode("utf-8", "replace")
            if framing == "sse":
                for event in sse.close():
                    yield event.data
            elif pending.strip():
                yield pending.decode("utf-8", "replace")
    except httpx.TimeoutException as e:
        raise ProviderError(f"{label}: timed out ({type(e).__name__})", retryable=True) from None
    except httpx.TransportError as e:
        raise ProviderError(f"{label}: connection failed ({type(e).__name__})", retryable=True) from None


def scrub(text: str, headers: dict[str, str]) -> str:
    """Remove this request's own credentials from text the upstream sent back (some echo the key)."""
    return obs.scrub(text, credentials_in(headers))


def credentials_in(headers: dict[str, str]) -> list[str]:
    secrets = []
    for name, value in headers.items():
        if name.lower() in _CREDENTIAL_HEADERS and value:
            secrets.append(value.split(" ", 1)[1] if name.lower() == "authorization" and " " in value else value)
    return secrets


async def _http_error(label: str, response: httpx.Response, headers: dict[str, str]) -> ProviderError:
    body = bytearray()
    async for chunk in response.aiter_bytes():
        body += chunk
        if len(body) >= MAX_ERROR_BODY_BYTES:
            break
    raw = bytes(body[:MAX_ERROR_BODY_BYTES])
    detail = scrub(error_message(raw, limit=None), headers)[:300]
    if key_rejected(response.status_code, raw):
        return key_error(label, response.status_code, detail)
    retryable = response.status_code in RETRYABLE_STATUS or error_code(raw) in RETRYABLE_CODES
    error = ProviderError(f"{label}: HTTP {response.status_code}" + (f": {detail}" if detail else ""),
                          retryable=retryable, status=response.status_code)
    wait = retry_after(response.headers.get("retry-after"))
    if wait is not None:
        error.details["retry_after"] = wait
    return error


def retry_after(value: str | None) -> float | None:
    """Seconds from a Retry-After header (the delay form; an HTTP date is rare from these APIs)."""
    try:
        seconds = float(value) if value else None
    except ValueError:
        return None
    return seconds if seconds is not None and 0 <= seconds < 86_400 else None


def error_message(body: bytes | str | dict, *, limit: int | None = 300) -> str:
    """Best-effort human message from the error shapes providers use."""
    data = body
    if isinstance(body, (bytes, str)):
        try:
            data = json.loads(body)
        except ValueError:
            text = (body.decode("utf-8", "replace") if isinstance(body, bytes) else body).strip()
            return text if limit is None else text[:limit]
    if isinstance(data, list) and data:  # Gemini sometimes wraps errors in a list
        data = data[0]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str):
            return err["message"] if limit is None else err["message"][:limit]
        if isinstance(err, str):
            return err if limit is None else err[:limit]
        if isinstance(data.get("message"), str):
            return data["message"] if limit is None else data["message"][:limit]
    return ""


# How providers say the key itself is wrong: OpenAI-style codes, Anthropic's error type, Gemini's reason.
KEY_REJECTED = frozenset({"invalid_api_key", "authentication_error", "API_KEY_INVALID", "API_KEY_EXPIRED"})


def key_rejected(status: int, body: bytes) -> bool:
    """Did the provider refuse the API key (not the request)? HTTP 401, or its own word for a bad key."""
    if status == 401:
        return True
    try:
        data = json.loads(body)
    except ValueError:
        return False
    data = data[0] if isinstance(data, list) and data else data
    err = data.get("error") if isinstance(data, dict) else None
    if not isinstance(err, dict):
        return False
    details = err.get("details")
    reasons = [d.get("reason") for d in details if isinstance(d, dict)] if isinstance(details, list) else []
    said = [err.get("code"), err.get("type"), err.get("status"), *reasons]
    return any(isinstance(word, str) and word in KEY_REJECTED for word in said)


def key_error(label: str, status: int, detail: str) -> ProviderError:
    """The key itself was refused: not the model, not Mei. Said plainly, with what to do about it."""
    error = ProviderError(f"{label} rejected the API key (HTTP {status}" + (f": {detail}" if detail else "") +
                          "). Enter a new one in Mei's Settings.", status=status)
    error.details["key_rejected"] = True
    return error


def error_code(body: bytes) -> str:
    """The provider's machine-readable error code (`error.code`), if it gave one."""
    try:
        data = json.loads(body)
    except ValueError:
        return ""
    err = data.get("error") if isinstance(data, dict) else None
    code = err.get("code") if isinstance(err, dict) else None
    return code if isinstance(code, str) else ""


def loads(data: str) -> dict | None:
    try:
        value = json.loads(data)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def as_int(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def first_int(record: dict, *keys: str) -> int | None:
    for key in keys:
        value = as_int(record.get(key))
        if value is not None:
            return value
    return None


def is_loopback_url(url: str) -> bool:
    """http(s) to localhost or a loopback address, with no userinfo. Anything unclear is remote:
    `https://localhost.example.com` and `https://localhost@example.com` both go elsewhere."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or "@" in parts.netloc:
        return False
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _local_ssl_context() -> ssl.SSLContext:
    """TLS context for direct loopback clients: honors SSL_CERT_FILE / SSL_CERT_DIR
    without enabling HTTP proxy environment inheritance (REL-06)."""
    ctx = ssl.create_default_context()
    cafile = os.environ.get("SSL_CERT_FILE")
    capath = os.environ.get("SSL_CERT_DIR")
    if cafile and os.path.isfile(cafile):
        ctx.load_verify_locations(cafile=cafile)
    if capath and os.path.isdir(capath):
        ctx.load_verify_locations(capath=capath)
    return ctx


def make_clients(*, user_agent: str) -> tuple[httpx.AsyncClient, httpx.AsyncClient]:
    """Return `(cloud_client, local_client)`: cloud inherits system proxies (`trust_env=True`), while
    local/loopback traffic uses a direct client (`trust_env=False`) that still honors custom CA env
    vars (`SSL_CERT_FILE` / `SSL_CERT_DIR`) without inheriting HTTP proxies (SEC-03, REL-06)."""
    headers = {"User-Agent": user_agent}
    cloud = httpx.AsyncClient(http2=False, follow_redirects=False, headers=headers, trust_env=True)
    local = httpx.AsyncClient(http2=False, follow_redirects=False, headers=headers, trust_env=False,
                              verify=_local_ssl_context())
    return cloud, local


def select_client(url: str, *, cloud: httpx.AsyncClient, local: httpx.AsyncClient | None) -> httpx.AsyncClient:
    """Use the direct `trust_env=False` client for loopback endpoints; proxy-aware client otherwise."""
    if local is not None and is_loopback_url(url):
        return local
    return cloud


def check_key_transport(url: str, label: str) -> None:
    """A key goes over https, or over plain http only to this computer (decision 0033): on any other
    network it would travel in the clear. Raises ProviderError saying so."""
    try:
        parts = urlsplit(url)
        host = parts.hostname or ""
    except ValueError:
        return  # not a URL at all: the request itself will say so
    if parts.scheme != "http" or host == "localhost":
        return
    try:
        if ipaddress.ip_address(host).is_loopback:
            return
    except ValueError:
        pass
    raise ProviderError(f"{label}: Mei won't send your key over plain http to {host}; use an https address, "
                        "or remove the key")
