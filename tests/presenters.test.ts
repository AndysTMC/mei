/**
 * Unit tests for decomposed Shell presenters (`DraftPresenter`, `VoicePresenter`, `WorkPresenter`):
 * - Per-conversation draft & attachment isolation (UI-03, UX-101)
 * - Live voice attachment scoping across conversation switches (VOI-101)
 * - Bounded picture cache eviction and pause/resume failure handling (UI-02)
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import assert from 'node:assert/strict';
import test from 'node:test';

import { TimelineLimits } from '../src/domain/contracts/constants.js';
import type { Attachment, Envelope, Picture, VoiceStateName } from '../src/domain/contracts/protocol.js';
import type { LoadedConversation } from '../src/domain/state/projection.js';
import { DraftPresenter } from '../src/shell/presenters/draftPresenter.js';
import { VoicePresenter, type VoicePresenterHost } from '../src/shell/presenters/voicePresenter.js';
import { WorkPresenter, type WorkPresenterHost } from '../src/shell/presenters/workPresenter.js';

function fileAttachment(path: string): Attachment {
    return { kind: 'files', app_id: '', window_title: '', text: '', paths: [path] };
}

test('DraftPresenter isolates text and attachments per conversation without leaks', () => {
    const drafts = new DraftPresenter();
    drafts.saveText('conv-a', 'draft A');
    drafts.setAttachment('conv-a', fileAttachment('/tmp/a.txt'));
    drafts.saveText('conv-b', 'draft B');

    assert.equal(drafts.getText('conv-a'), 'draft A');
    assert.equal(drafts.getText('conv-b'), 'draft B');
    assert.deepEqual(drafts.getAttachment('conv-a'), fileAttachment('/tmp/a.txt'));
    assert.equal(drafts.getAttachment('conv-b'), null);

    drafts.deleteConversation('conv-a');
    assert.equal(drafts.getText('conv-a'), '');
    assert.equal(drafts.getAttachment('conv-a'), null);
    assert.equal(drafts.getText('conv-b'), 'draft B');
});

test('VoicePresenter scopes Live attachments to the bound conversation (VOI-101)', async () => {
    const calls: { method: string; args?: object }[] = [];
    const shownAttachments: (Attachment | null)[] = [];
    const drafts = new DraftPresenter();
    let current: string | null = 'conv-a';

    const host: VoicePresenterHost = {
        get destroyed() { return false; },
        get currentConversation() { return current; },
        get popupOpen() { return true; },
        call: async (method, args) => {
            calls.push({ method, args });
            return {} as never;
        },
        getDraftAttachment: id => drafts.getAttachment(id),
        clearDraftAttachment: id => drafts.clearAttachment(id),
        showAttachment: att => shownAttachments.push(att),
        showVoice: () => {},
        dictateText: () => {},
        voiceLevel: () => {},
        setReading: () => {},
        hideVoiceError: () => {},
        showVoiceUnavailable: () => {},
        showFailure: () => {},
        openPopup: () => {},
        loadChat: () => {},
        notifyStateChanged: () => {},
        logDebug: () => {},
    };

    const voice = new VoicePresenter(host);
    drafts.setAttachment('conv-a', fileAttachment('/tmp/a.txt'));
    drafts.setAttachment('conv-b', fileAttachment('/tmp/b.txt'));

    // Live starts on conv-a -> forwards conv-a's attachment.
    const stateEvt = (state: VoiceStateName, convId: string | null): Envelope => ({
        v: 2, type: 'voice.state', event_id: 'e1', seq: null, epoch: 'ep', at: '2026-12-03T00:00:00Z',
        conversation_id: convId, task_id: null, required: false,
        payload: { state, note: '', conversation_id: convId, dictating: false },
    });
    assert.equal(voice.handleEvent(stateEvt('listening', 'conv-a')), true);
    assert.deepEqual(calls.at(-1), { method: 'VoiceAttach', args: { attachment: fileAttachment('/tmp/a.txt') } });

    // User switches to conv-b while Live stays bound to conv-a -> clears runtime Live attachment
    // rather than forwarding conv-b's attachment to conv-a!
    current = 'conv-b';
    voice.syncAttachment();
    assert.deepEqual(shownAttachments.at(-1), fileAttachment('/tmp/b.txt'));
    assert.deepEqual(calls.at(-1), { method: 'VoiceAttach', args: { attachment: null } });

    // Switching back to conv-a restores conv-a's attachment on Live, and thinking clears ONLY conv-a.
    current = 'conv-a';
    voice.syncAttachment();
    assert.deepEqual(calls.at(-1), { method: 'VoiceAttach', args: { attachment: fileAttachment('/tmp/a.txt') } });
    voice.handleEvent(stateEvt('thinking', 'conv-a'));
    assert.equal(drafts.getAttachment('conv-a'), null);
    assert.deepEqual(drafts.getAttachment('conv-b'), fileAttachment('/tmp/b.txt'));
});

test('WorkPresenter bounds picture cache FIFO and surfaces pause/resume RPC outcomes', async () => {
    const calls: string[] = [];
    let failNext = false;
    let retried = 0;
    let failed = 0;

    const host: WorkPresenterHost = {
        destroyed: false,
        currentConversation: 'conv-1',
        workTaskId: 'task-1',
        workPicture: null,
        isDev: false,
        loadedConversation: () => undefined as LoadedConversation | undefined,
        nextCommandId: () => 'cmd-1',
        call: async (method, args) => {
            calls.push(method);
            if (failNext) throw new Error('boom');
            if (method === 'LatestPicture') {
                const taskId = (args as { task_id: string }).task_id;
                const picture: Picture = {
                    task_id: taskId, action_id: `act-${taskId}`, path: `/tmp/${taskId}.png`, width: 100, height: 100, taken_at: 1,
                };
                return { picture } as never;
            }
            return {} as never;
        },
        showWork: () => {},
        showWorkPicture: () => {},
        hideError: () => {},
        retryInteraction: () => { retried++; },
        showFailure: () => { failed++; },
        logWarn: () => {},
    };

    const work = new WorkPresenter(host);
    // Fill past MAX_PICTURES_CACHE to verify eviction without unbounded growth.
    for (let i = 0; i < TimelineLimits.MAX_PICTURES_CACHE + 2; i++) {
        await work.findPicture(`t-${i}`, `act-t-${i}`);
    }
    const callsBefore = calls.length;
    // Most recent entry is cached (zero RPC).
    await work.findPicture(`t-${TimelineLimits.MAX_PICTURES_CACHE + 1}`, `act-t-${TimelineLimits.MAX_PICTURES_CACHE + 1}`);
    assert.equal(calls.length, callsBefore);
    // Oldest entry was evicted (requires RPC again).
    await work.findPicture('t-0', 'act-t-0');
    assert.equal(calls.length, callsBefore + 1);

    assert.equal(await work.pause('task-1'), true);
    assert.equal(await work.resume('task-1'), true);
    failNext = true;
    assert.equal(await work.pause('task-1'), false);
    assert.equal(await work.resume('task-1'), false);
    assert.equal(retried, 1);
    assert.equal(failed, 2);
});
