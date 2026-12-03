/**
 * Provider API keys in the keyring (ADR 0005), through libsecret. The extension never reads a
 * key's value: the runtime uses keys itself. Settings only asks whether one is saved (from the
 * item's attributes, without unlocking the secret) and saves new ones.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import { Logger, Tag } from '../glib/logger.js';

type SecretNamespace = {
    Schema: {
        ['new'](name: string, flags: number, attributes: Record<string, number>): unknown;
    };
    SchemaFlags: {
        NONE: number;
    };
    SchemaAttributeType: {
        STRING: number;
    };
    SearchFlags: {
        NONE: number;
    };
    COLLECTION_DEFAULT: string;
    password_search(schema: unknown, attributes: Record<string, string>, flags: number, cancellable: null, callback: (source: unknown, result: unknown) => void): void;
    password_search_finish(result: unknown): unknown[];
    password_store(schema: unknown, attributes: Record<string, string>, collection: string, label: string, password: string, cancellable: null, callback: (source: unknown, result: unknown) => void): void;
    password_store_finish(result: unknown): boolean;
    password_clear(schema: unknown, attributes: Record<string, string>, cancellable: null, callback: (source: unknown, result: unknown) => void): void;
    password_clear_finish(result: unknown): boolean;
};

const SCHEMA_NAME = 'com.andystmc.mei.provider-api-key';
const EXTENSION_ID = 'mei@andystmc.com';
const SECRET_IMPORT = 'gi://Secret?version=1';
/** Minimum length for newly saved provider API keys, aligned with exact-match stream scrubbing (SEC-04). */
export const MIN_API_KEY_LENGTH = 8;

let secretModulePromise: Promise<SecretNamespace | null> | null = null;
let schema: unknown | null = null;

/** Validate a newly entered API key before storing it in the keyring; returns an error message or null. */
export function validateProviderApiKey(apiKey: string): string | null {
    const key = apiKey.trim();
    if (!key) return null;
    if (key.length < MIN_API_KEY_LENGTH)
        return `API keys must be at least ${MIN_API_KEY_LENGTH} characters long.`;
    return null;
}

/** Whether a key is saved for `provider`; null when the keyring can't be reached. */
export async function hasProviderApiKey(provider: string): Promise<boolean | null> {
    const Secret = await getSecretModule();
    if (!Secret) return null;

    return new Promise(resolve => {
        Secret.password_search(getSchema(Secret), getAttributes(provider), Secret.SearchFlags.NONE, null, (_source, result) => {
            try {
                resolve(Secret.password_search_finish(result).length > 0);
            } catch (e) {
                Logger.warn(Tag.Prefs, `Checking the ${provider} API key failed: ${e}`);
                resolve(null);
            }
        });
    });
}

/** Save a key, or remove it with ''. Throws if the keyring can't take it: there is no fallback store. */
export async function saveProviderApiKey(provider: string, apiKey: string): Promise<void> {
    const key = apiKey.trim();
    if (!key) {
        await clearProviderApiKey(provider);
        return;
    }
    const invalid = validateProviderApiKey(key);
    if (invalid)
        throw new Error(invalid);
    if (!await storeProviderApiKey(provider, key))
        throw new Error('The keyring is unavailable or locked, so the key was not saved.');
}

async function storeProviderApiKey(provider: string, apiKey: string): Promise<boolean> {
    const Secret = await getSecretModule();
    if (!Secret) return false;

    return new Promise((resolve, reject) => {
        Secret.password_store(
            getSchema(Secret),
            getAttributes(provider),
            Secret.COLLECTION_DEFAULT,
            `Mei ${provider} API key`,
            apiKey,
            null,
            (_source, result) => {
                try {
                    resolve(Boolean(Secret.password_store_finish(result)));
                } catch (e) {
                    reject(e);
                }
            }
        );
    });
}

async function clearProviderApiKey(provider: string): Promise<void> {
    const Secret = await getSecretModule();
    if (!Secret)
        throw new Error('The keyring is unavailable or locked, so the key could not be removed.');

    return new Promise((resolve, reject) => {
        Secret.password_clear(getSchema(Secret), getAttributes(provider), null, (_source, result) => {
            try {
                // `password_clear_finish` returns false when no matching secret existed (not an error, CR-H10).
                Secret.password_clear_finish(result);
                resolve();
            } catch (e) {
                reject(e);
            }
        });
    });
}

async function getSecretModule(): Promise<SecretNamespace | null> {
    if (!secretModulePromise) {
        secretModulePromise = import(SECRET_IMPORT)
            .then(module => {
                const Secret = (module.default ?? module) as SecretNamespace;
                Logger.info(Tag.Extension, 'libsecret API key storage is available');
                return Secret;
            })
            .catch(e => {
                Logger.warn(Tag.Extension, `libsecret API key storage unavailable: ${e}`);
                return null;
            });
    }

    return secretModulePromise;
}

function getSchema(Secret: SecretNamespace): unknown {
    if (!schema) {
        schema = Secret.Schema['new'](SCHEMA_NAME, Secret.SchemaFlags.NONE, {
            extension: Secret.SchemaAttributeType.STRING,
            provider: Secret.SchemaAttributeType.STRING,
        });
    }
    return schema;
}

function getAttributes(provider: string): Record<string, string> {
    return {
        extension: EXTENSION_ID,
        provider,
    };
}
