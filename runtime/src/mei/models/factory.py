"""Build the right `ModelProvider` adapter for a user's provider settings."""

import logging
import os
from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

import httpx

from mei.models.base import ModelProvider, OriginGuard, Provider, ProviderError
from mei.models.middleware.scrubbing import KeyScrubbingProvider
from mei.models.providers.anthropic import AnthropicProvider
from mei.models.providers.fake import FakeProvider
from mei.models.providers.gemini import GeminiProvider
from mei.models.providers.ollama import OllamaProvider
from mei.models.providers.openai_chat import OpenAIChatProvider
from mei.models.providers.profiles import PROFILES, credential_headers, resolve
from mei.models.transport.catalog import DEFAULT_ORIGIN_GUARD
from mei.models.transport.http import check_key_transport, select_client
from mei.protocol import ProviderConfig

log = logging.getLogger("mei.models.factory")

KeyLookup = Callable[[str], Awaitable[str]]


def fake_provider_allowed() -> bool:
    """The scripted FakeProvider is test/eval-only; never reachable in production without opt-in."""
    return os.environ.get("MEI_ALLOW_FAKE_PROVIDER") == "1"


def label_of(cfg: ProviderConfig) -> str:
    if cfg.id == "fake":
        return "Fake"
    profile = PROFILES.get(cfg.id)
    return profile.label if profile else (cfg.id or "none")


def deepseek_body(model: str, thinking: str, effort: str) -> dict:
    """DeepSeek V4+ accept top-level `thinking` and `reasoning_effort`."""
    m = model.strip().lower()
    if not m.startswith("deepseek-v") or m.startswith("deepseek-v3") or thinking not in ("enabled", "disabled"):
        return {}
    body: dict = {"thinking": {"type": thinking}}
    if thinking == "enabled":
        body["reasoning_effort"] = effort if effort in ("low", "max") else "high"
    return body


ConfiguredUrlSource = str | Callable[[str], str | None] | None


def _validate_http_url(url: str, label: str) -> None:
    try:
        parts = urlsplit(url)
    except ValueError:
        parts = None
    if parts is None or parts.scheme not in ("http", "https") or not parts.netloc:
        raise ProviderError(
            f"{label}: invalid endpoint URL {url!r} (expected an http:// or https:// address).",
            retryable=False,
        )


class ProviderFactory:
    """Constructs concrete `ModelProvider` adapters wrapped in `KeyScrubbingProvider` when keyed."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        key_for: KeyLookup,
        *,
        local_client: httpx.AsyncClient | None = None,
        origin_guard: OriginGuard = DEFAULT_ORIGIN_GUARD,
    ) -> None:
        self._client = client
        self._local_client = local_client
        self._key_for = key_for
        self._origin_guard = origin_guard

    async def create(self, cfg: ProviderConfig, *, configured_url: ConfiguredUrlSource = None) -> ModelProvider:
        if cfg.id == "fake":
            if not fake_provider_allowed():
                raise ProviderError("The scripted test provider is disabled outside test environments.")
            return FakeProvider({**cfg.options, "model": cfg.model or "fake-1"})
        profile = PROFILES.get(cfg.id)
        if profile is None:
            raise ProviderError("No model provider is configured.")
        if not profile.selectable:
            raise ProviderError(profile.unavailable or f"{profile.label} is no longer available.")
        r = resolve(cfg.id, model=cfg.model, url=cfg.url)
        label = profile.label
        _validate_http_url(r.url, label)
        key = (await self._key_for(cfg.id) or "").strip()
        if profile.auth != "none" and not key:
            log.warning("no API key in the keyring for %s", cfg.id)
        # Resolve current configured endpoint AFTER awaiting keyring lookup so concurrent Settings
        # updates cannot race credential authorization (SEC-102).
        effective_configured = configured_url(cfg.id) if callable(configured_url) else configured_url
        if key:
            if effective_configured is not None and not self._origin_guard.allows_chat(
                cfg.id, r.url, effective_configured,
            ):
                raise ProviderError(
                    f"{label}: this task's endpoint no longer matches the endpoint configured in Settings. "
                    "Start a new request to use the updated endpoint.",
                    retryable=False,
                )
            check_key_transport(r.url, label)
        http = select_client(r.url, cloud=self._client, local=self._local_client)
        headers = {**profile.headers, **credential_headers(profile, key)}
        if r.api_mode == "anthropic_messages":
            adapter: ModelProvider = AnthropicProvider(
                http, label=label, url=r.url, model=r.model, headers=_without_version(headers),
            )
        elif profile.transport == "gemini":
            adapter = GeminiProvider(http, label=label, base_url=r.url, model=r.model, headers=headers)
        elif profile.transport == "ollama":
            adapter = OllamaProvider(http, label=label, url=r.url, model=r.model, headers=headers)
        else:
            extra = deepseek_body(r.model, cfg.thinking, cfg.reasoning_effort) if cfg.id == "deepseek" else {}
            adapter = OpenAIChatProvider(
                http, label=label, url=r.url, model=r.model, headers=headers, extra_body=extra,
                echo_reasoning=cfg.id == "deepseek", include_usage=profile.stream_usage,
            )
        return KeyScrubbingProvider(adapter, key) if key else adapter


async def build(
    cfg: ProviderConfig,
    client: httpx.AsyncClient,
    key_for: KeyLookup,
    *,
    local_client: httpx.AsyncClient | None = None,
    configured_url: ConfiguredUrlSource = None,
    origin_guard: OriginGuard = DEFAULT_ORIGIN_GUARD,
) -> Provider:
    """Build a provider adapter for `cfg` via `ProviderFactory`."""
    return await ProviderFactory(
        client, key_for, local_client=local_client, origin_guard=origin_guard,
    ).create(cfg, configured_url=configured_url)


def _without_version(headers: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() != "anthropic-version"}


__all__ = [
    "KeyLookup",
    "KeyScrubbingProvider",
    "ProviderFactory",
    "build",
    "deepseek_body",
    "fake_provider_allowed",
    "label_of",
]
