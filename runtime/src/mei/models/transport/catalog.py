"""Model discovery for configured providers.

Lists a provider's models with the user's key, follows pagination only on the same origin (a
catalog must not be able to send our key elsewhere), and falls back to the profile's suggested
models when a key is required but missing.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from mei.models.base import OriginGuard, ProviderError
from mei.models.providers.profiles import PROFILES, credential_headers
from mei.models.transport.http import (
    TIMEOUT,
    check_key_transport,
    error_message,
    key_error,
    key_rejected,
    scrub,
    select_client,
)
from mei.ops.logging import redact

log = logging.getLogger("mei.providers")

MAX_PAGES = 10
MAX_PAGE_BYTES = 4 * 1024 * 1024
MAX_MODELS = 10_000
_URL_RE = re.compile(r"^(https?://[^/?#]+)([^?#]*)", re.IGNORECASE)


@dataclass
class ModelList:
    models: list[str]
    requires_key: bool
    from_fallback: bool = False


@dataclass
class Endpoint:
    url: str
    headers: dict[str, str] = field(default_factory=dict)
    requires_key: bool = False
    kind: str = "openai"


def model_list_url(chat_url: str, model_path: str, *, chat_suffix: str | None = None) -> str:
    """Derive a catalog URL from a chat URL (e.g. …/v1/chat/completions → …/v1/models)."""
    m = _URL_RE.match(chat_url.strip())
    if not m:
        return chat_url
    origin, path = m.group(1), (m.group(2) or "").rstrip("/")
    chat_suffix = chat_suffix or ("/chat" if model_path == "/api/tags" else "/chat/completions")
    version, _, name = model_path.rpartition("/")
    if path.endswith(chat_suffix):
        return f"{origin}{path[: -len(chat_suffix)]}/{name}"
    if not path:
        return f"{origin}{model_path}"
    return f"{origin}{path}/{name}" if version and path.endswith(version) else f"{origin}{path}{model_path}"


def _profile(provider_id: str):
    profile = PROFILES.get(provider_id)
    if profile is None:
        raise ProviderError(f"Unknown provider {provider_id!r}.")
    return profile


def endpoint(provider_id: str, *, url: str = "", api_key: str = "") -> Endpoint:
    profile = _profile(provider_id)
    headers = {**profile.headers, **credential_headers(profile, api_key)}
    if provider_id == "custom" and not url.strip():
        raise ProviderError("Enter an endpoint URL to fetch models.")
    path = "/api/tags" if provider_id == "ollama" else "/v1/models"
    if provider_id == "gemini" and url.strip():
        target = f"{url.strip().rstrip('/')}/models?pageSize=1000"
    elif url.strip():
        target = model_list_url(url, path, chat_suffix="/messages" if profile.transport == "anthropic" else None)
    else:
        target = profile.models_url or model_list_url(profile.chat_url, path)
    return Endpoint(target, headers, requires_key=profile.auth != "none" and provider_id != "openrouter",
                    kind=profile.model_kind)


class ConfiguredOriginGuard(OriginGuard):
    """Default origin guard binding stored credentials to built-in or currently configured origins (SEC-10, SEC-102)."""

    def allows_discovery(self, provider_id: str, requested_url: str, configured_url: str) -> bool:
        profile = PROFILES.get(provider_id)
        if profile is None:
            return False
        effective_target = requested_url.strip() or profile.models_url or profile.chat_url
        if configured_url.strip():
            configured_origin = _origin(configured_url)
            return bool(configured_origin) and _origin(effective_target) == configured_origin
        if not requested_url.strip():
            return True  # provider default with no custom endpoint configured
        allowed = {_origin(profile.chat_url), _origin(profile.models_url)} - {""}
        return _origin(requested_url) in allowed

    def allows_chat(self, provider_id: str, resolved_url: str, configured_url: str) -> bool:
        profile = PROFILES.get(provider_id)
        if profile is None:
            return False
        target = _origin(resolved_url)
        if not target:
            return False
        if configured_url.strip():
            # When an explicit custom endpoint is configured, the current key belongs only to that origin.
            return target == _origin(configured_url)
        allowed = {_origin(profile.chat_url), _origin(profile.models_url)} - {""}
        return target in allowed


DEFAULT_ORIGIN_GUARD: OriginGuard = ConfiguredOriginGuard()


def credential_allowed(provider_id: str, requested_url: str, configured_url: str) -> bool:
    """Whether a stored key may be sent to `requested_url` for model discovery (§13.7)."""
    return DEFAULT_ORIGIN_GUARD.allows_discovery(provider_id, requested_url, configured_url)


def chat_credential_allowed(provider_id: str, resolved_url: str, configured_url: str) -> bool:
    """Whether `provider_id`'s current key may be attached to `resolved_url` at chat dispatch (SEC-10)."""
    return DEFAULT_ORIGIN_GUARD.allows_chat(provider_id, resolved_url, configured_url)


def _origin(url: str) -> str:
    parts = urlsplit(url.strip())
    return f"{parts.scheme}://{parts.netloc}".lower() if parts.scheme in ("http", "https") and parts.netloc else ""


def parse_models(text: str, kind: str) -> list[str]:
    """Model ids from one catalog page. Raises ValueError if the page isn't JSON."""
    data = json.loads(text)
    out: list[str] = []
    seen: set[str] = set()
    for item in _catalog_items(data, kind):
        if not isinstance(item, dict):
            continue
        methods = item.get("supportedGenerationMethods")
        if kind == "gemini" and isinstance(methods, list) and "generateContent" not in methods:
            continue  # embedding-only and similar models can't chat
        value = _model_id(item, kind)
        if value and value not in seen:
            seen.add(value)
            out.append(value)
            if len(out) >= MAX_MODELS:
                break
    return out


def _catalog_items(data: object, kind: str) -> list:
    if kind in ("gemini", "ollama"):
        items = _field(data, "models")
    else:
        items = _field(data, "data")
    return items if isinstance(items, list) else []


def _field(data: object, name: str) -> object:
    return data.get(name) if isinstance(data, dict) else None


def _model_id(item: dict, kind: str) -> str:
    if kind == "gemini":
        value = item.get("name")
        return value.removeprefix("models/") if isinstance(value, str) else ""
    value = item.get("name") or item.get("model") if kind == "ollama" else item.get("id") or item.get("display_name")
    return value if isinstance(value, str) else ""


def next_page_url(current: str, text: str, kind: str) -> str | None:
    try:
        root = json.loads(text)
    except ValueError:
        return None
    if not isinstance(root, dict):
        return None
    nxt = root.get("next")
    if isinstance(nxt, str) and _same_origin(current, nxt):
        return nxt
    token = root.get("nextPageToken") or root.get("next_page_token")
    if isinstance(token, str) and token:
        return _with_param(current, "pageToken" if kind == "gemini" else "page_token", token)
    if root.get("has_more") is True and isinstance(root.get("data"), list) and root["data"]:
        last = root["data"][-1]
        if isinstance(last, dict) and isinstance(last.get("id"), str) and last["id"]:
            return _with_param(current, "after_id", last["id"])
    return None


async def list_models(client: httpx.AsyncClient, provider_id: str, *, url: str = "", api_key: str = "",
                      local_client: httpx.AsyncClient | None = None) -> ModelList:
    profile = _profile(provider_id)
    if not profile.selectable:
        raise ProviderError(profile.unavailable or f"{profile.label} is no longer available.")
    api_key = api_key.strip()
    ep = endpoint(provider_id, url=url, api_key=api_key)
    if not _origin(ep.url):
        raise ProviderError(f"{profile.label}: invalid endpoint URL {ep.url!r} (expected http:// or https://).")
    fallback = list(profile.fallback_models)
    if ep.requires_key and not api_key:
        return ModelList(fallback, requires_key=True, from_fallback=True)
    if api_key:
        check_key_transport(ep.url, profile.label)
    http = select_client(ep.url, cloud=client, local=local_client)
    models: list[str] = []
    seen: set[str] = set()
    page: str | None = ep.url
    for _ in range(MAX_PAGES):
        if not page or len(models) >= MAX_MODELS:
            break
        text = await _get(http, page, ep.headers, profile.label)
        try:
            found = parse_models(text, ep.kind)
        except ValueError:
            raise ProviderError(f"{profile.label}: the model list from {page} isn't JSON (check the endpoint URL)") \
                from None
        for model_id in found:
            if _looks_like_credential(model_id, api_key):
                log.warning("%s: dropped model catalog entry containing a reflected credential", profile.label)
                continue
            if model_id not in seen:
                seen.add(model_id)
                models.append(model_id)
                if len(models) >= MAX_MODELS:
                    break
        page = next_page_url(page, text, ep.kind)
    if models:
        return ModelList(models, requires_key=ep.requires_key)
    return ModelList(fallback, requires_key=ep.requires_key, from_fallback=bool(fallback))


async def _get(client: httpx.AsyncClient, url: str, headers: dict[str, str], label: str) -> str:
    try:
        async with client.stream("GET", url, headers=headers, timeout=TIMEOUT) as response:
            is_error = response.status_code >= 400
            cap = 65_536 if is_error else MAX_PAGE_BYTES
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body += chunk
                if len(body) > cap:
                    if is_error:
                        break
                    raise ProviderError(f"{label}: model list is larger than {MAX_PAGE_BYTES} bytes")
            raw = bytes(body[:cap])
            if is_error:
                detail = scrub(error_message(raw, limit=None), headers)[:300]
                if key_rejected(response.status_code, raw):
                    raise key_error(label, response.status_code, detail)
                raise ProviderError(f"{label}: HTTP {response.status_code}" + (f": {detail}" if detail else ""),
                                    status=response.status_code)
            return raw.decode("utf-8", "replace")
    except httpx.TimeoutException:
        raise ProviderError(f"{label}: timed out listing models", retryable=True) from None
    except httpx.TransportError as e:
        raise ProviderError(f"{label}: connection failed ({type(e).__name__})", retryable=True) from None


def _looks_like_credential(model_id: str, api_key: str) -> bool:
    """True if a catalog model ID reflects the sent credential or matches secret patterns (SEC-04)."""
    secret = api_key.strip()
    if secret:
        if len(secret) >= 8 and secret in model_id:
            return True
        if len(secret) < 8 and re.search(rf"(?<![A-Za-z0-9_]){re.escape(secret)}(?![A-Za-z0-9_])", model_id):
            return True
    return redact(model_id) != model_id


def _same_origin(a: str, b: str) -> bool:
    oa, ob = _origin(a), _origin(b)
    return bool(oa) and oa == ob


def _with_param(url: str, key: str, value: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if k != key] + [(key, value)]
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))
