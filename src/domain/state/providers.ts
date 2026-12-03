/**
 * Minimal UI-only provider catalog metadata (ADR 0002).
 *
 * Transport URLs, headers, API modes, and fallback model lists live exclusively in the Python
 * runtime (`runtime/src/mei/providers/profiles.py`).
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type { ProviderId } from './providerTypes.js';

export type ProviderType = 'local' | 'cloud' | 'custom';
export type ProviderAuthType = 'none' | 'bearer' | 'api_key';

export interface ProviderProfile {
    id: ProviderId;
    aliases: readonly string[];
    label: string;
    type: ProviderType;
    authType: ProviderAuthType;
    selectable: boolean;
}

export const PROVIDER_PROFILES: Record<ProviderId, ProviderProfile> = {
    ollama: profile('ollama', 'Ollama', 'local', 'none', { aliases: ['local'] }),
    llamacpp: profile('llamacpp', 'llama.cpp', 'local', 'none', { aliases: ['llama.cpp', 'llama-cpp'] }),
    lmstudio: profile('lmstudio', 'LM Studio', 'local', 'none', { aliases: ['lm-studio'] }),
    openai: profile('openai', 'OpenAI', 'cloud', 'bearer'),
    anthropic: profile('anthropic', 'Anthropic', 'cloud', 'api_key'),
    gemini: profile('gemini', 'Gemini', 'cloud', 'api_key'),
    groq: profile('groq', 'Groq', 'cloud', 'bearer'),
    mistral: profile('mistral', 'Mistral', 'cloud', 'bearer'),
    openrouter: profile('openrouter', 'OpenRouter', 'cloud', 'bearer', { aliases: ['or'] }),
    deepseek: profile('deepseek', 'DeepSeek', 'cloud', 'bearer'),
    fireworks: profile('fireworks', 'Fireworks AI', 'cloud', 'bearer'),
    nvidia: profile('nvidia', 'NVIDIA NIM', 'cloud', 'bearer', { aliases: ['nim'] }),
    opencode: profile('opencode', 'OpenCode (unavailable)', 'cloud', 'bearer', {
        aliases: ['opencode-go', 'opencode-zen', 'go', 'zen'],
        selectable: false,
    }),
    githubcopilot: profile('githubcopilot', 'GitHub Models (retired)', 'cloud', 'bearer', {
        aliases: ['github', 'github-models'],
        selectable: false,
    }),
    custom: profile('custom', 'Custom', 'custom', 'none', { aliases: ['vllm'] }),
};

function profile(
    id: ProviderId,
    label: string,
    type: ProviderType,
    authType: ProviderAuthType,
    options: Partial<Pick<ProviderProfile, 'aliases' | 'selectable'>> = {}
): ProviderProfile {
    return {
        id,
        aliases: [],
        label,
        type,
        authType,
        selectable: true,
        ...options,
    };
}

export function getProviderProfile(provider: ProviderId): ProviderProfile {
    return PROVIDER_PROFILES[provider];
}

export function resolveProviderId(value: string): ProviderId | null {
    const normalized = value.trim().toLowerCase();
    for (const provider of Object.values(PROVIDER_PROFILES)) {
        if (provider.id === normalized || provider.aliases.includes(normalized)) return provider.id;
    }
    return null;
}
