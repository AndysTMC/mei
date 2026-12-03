import assert from 'node:assert/strict';
import test from 'node:test';

import { redactSensitiveText } from '../src/domain/state/redaction.js';
import { MIN_API_KEY_LENGTH, saveProviderApiKey, validateProviderApiKey } from '../src/client/keyring/secretStore.js';

test('redactSensitiveText removes URL, header, JSON, and userinfo credentials', () => {
    const secret = 'mei-super-secret-token';
    const input = [
        `https://user:${secret}@example.test/chat?api_key=${secret}&safe=yes`,
        `Authorization: Bearer ${secret}`,
        `x-api-key=${secret}`,
        `api_key="${secret}" token='${secret}'`,
        `{"access_token":"${secret}","safe":"visible"}`,
    ].join('\n');

    const output = redactSensitiveText(input);
    assert.doesNotMatch(output, new RegExp(secret));
    assert.match(output, /https:\/\/\*\*\*@example\.test\/chat\?api_key=\*\*\*&safe=yes/);
    assert.match(output, /Authorization: \*\*\*/);
    assert.match(output, /api_key="\*\*\*" token='\*\*\*'/);
    assert.match(output, /"access_token":"\*\*\*"/);
    assert.match(output, /"safe":"visible"/);
});

test('redactSensitiveText leaves ordinary provider diagnostics intact', () => {
    assert.equal(
        redactSensitiveText('POST https://example.test/v1/chat model=demo status=429'),
        'POST https://example.test/v1/chat model=demo status=429'
    );
});

test('redactSensitiveText masks bare sk- and AIza API keys', () => {
    const out = redactSensitiveText('OpenAI sk-proj-1234567890abcdefghij and Gemini AIzaSyD1234567890abcdefghi');
    assert.doesNotMatch(out, /sk-proj-/);
    assert.doesNotMatch(out, /AIzaSyD/);
    assert.equal(out, 'OpenAI *** and Gemini ***');
});

test('validateProviderApiKey and saveProviderApiKey reject short API keys (SEC-04)', async () => {
    assert.equal(MIN_API_KEY_LENGTH, 8);
    assert.equal(validateProviderApiKey(''), null);
    assert.equal(validateProviderApiKey('sk-12345'), null);
    assert.match(validateProviderApiKey('short') ?? '', /at least 8 characters/);
    await assert.rejects(() => saveProviderApiKey('custom', 'tok123'), /at least 8 characters/);
});
