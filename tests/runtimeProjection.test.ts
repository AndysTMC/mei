import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import test from 'node:test';

import { Projection } from '../src/domain/state/projection.js';
import { activeLabel } from '../src/domain/state/notices.js';
import type { AttachReply, Envelope, EventPayloadMap, KnownEventType } from '../src/domain/contracts/protocol.js';

interface Fixture {
    attach: AttachReply;
    before?: Envelope[];
    events: Envelope[];
    interrupted_at?: number;
    expect: { conversation_id: string; reply?: string; state: string };
}

function load(name: string): Fixture {
    return JSON.parse(readFileSync(`protocol/fixtures/${name}.json`, 'utf8')) as Fixture;
}

function replay(fx: Fixture): Projection {
    const p = new Projection();
    p.applyAttach(fx.attach);
    for (const e of fx.events) p.applyEvent(e);
    return p;
}

test('completed turn: messages, task state, and no leftover stream', () => {
    const fx = load('turn_completed');
    const p = replay(fx);
    const conv = p.loaded.get(fx.expect.conversation_id);
    assert.ok(conv);
    assert.deepEqual(conv.messages.map(m => m.role), ['user', 'assistant']);
    assert.equal(conv.messages[1].content, fx.expect.reply);
    assert.equal(conv.messages[1].thinking, 'Let me think.');
    assert.equal([...conv.tasks.values()][0].state, 'COMPLETED');
    assert.equal(p.activeTask(fx.expect.conversation_id), null);
    assert.equal(p.streams.size, 0);
    assert.deepEqual(p.summaries().map(s => s.id), [fx.expect.conversation_id]);
});

test('streaming text grows as a prefix of the final reply, and the task blocks input meanwhile', () => {
    const fx = load('turn_completed');
    const p = new Projection();
    p.applyAttach(fx.attach);
    let sawStream = false;
    for (const e of fx.events) {
        assert.notEqual(p.applyEvent(e), 'gap');
        const s = p.streamFor(fx.expect.conversation_id);
        if (s && s.text) {
            sawStream = true;
            assert.ok(fx.expect.reply!.startsWith(s.text));
            assert.ok(p.activeTask(fx.expect.conversation_id));
        }
    }
    assert.ok(sawStream);
});

test('a stopped turn keeps what streamed, finished with how it ended (decision 0038)', () => {
    const fx = load('turn_cancelled');
    const p = replay(fx);
    const conv = p.loaded.get(fx.expect.conversation_id)!;
    const task = [...conv.tasks.values()][0];
    assert.equal(task.state, 'CANCELLED');
    assert.ok(task.draft && task.draft.text.length > 0);
    assert.deepEqual(conv.messages.map(m => m.role), ['user', 'assistant']);
    const reply = conv.messages.at(-1)!.content;
    assert.ok(reply.startsWith(task.draft.text.trimEnd().slice(0, 10)), reply); // the words that streamed
    assert.match(reply, /Stopped\.\*?$/);
});

test('interrupted turn shows its draft, then resumes to completion', () => {
    const fx = load('interrupted_then_resumed');
    const p = new Projection();
    p.applyAttach(fx.attach);
    fx.events.slice(0, fx.interrupted_at).forEach(e => p.applyEvent(e));
    const interrupted = p.interruptedTask(fx.expect.conversation_id);
    assert.ok(interrupted && interrupted.draft && fx.expect.reply!.startsWith(interrupted.draft.text));
    assert.equal(p.activeTask(fx.expect.conversation_id), null); // interrupted doesn't block new input
    fx.events.slice(fx.interrupted_at).forEach(e => p.applyEvent(e));
    const conv = p.loaded.get(fx.expect.conversation_id)!;
    assert.equal(p.interruptedTask(fx.expect.conversation_id), null);
    assert.equal(conv.messages.at(-1)!.content, fx.expect.reply);
    assert.equal([...conv.tasks.values()][0].draft, undefined);
});

test('re-attaching mid-stream shows the partial reply at once and finishes it without gaps', () => {
    const fx = load('reattach_mid_stream');
    const p = new Projection();
    p.applyAttach({ epoch: fx.attach.epoch, seq: 0, mode: 'snapshot', snapshot: { conversations: [] }, streams: [] });
    for (const e of fx.before!) p.applyEvent(e);
    const before = p.streamFor(fx.expect.conversation_id)!.text;
    const results = p.applyAttach(fx.attach);
    assert.ok(!results.includes('gap'));
    const atAttach = p.streamFor(fx.expect.conversation_id)!;
    assert.ok(atAttach.text.length > before.length && fx.expect.reply!.startsWith(atAttach.text));
    let lastStreamText = '';
    for (const e of fx.events) {
        assert.notEqual(p.applyEvent(e), 'gap');
        const s = p.streamFor(fx.expect.conversation_id);
        if (s) lastStreamText = s.text;
    }
    assert.equal(lastStreamText, fx.expect.reply);
    assert.equal(p.loaded.get(fx.expect.conversation_id)!.messages.at(-1)!.content, fx.expect.reply);
});

test('duplicates are dropped and missing events are reported as gaps', () => {
    const fx = load('turn_completed');
    const durable = fx.events.filter(e => e.seq !== null);
    const p = new Projection();
    p.applyAttach(fx.attach);
    assert.equal(p.applyEvent(durable[0]), 'applied');
    assert.equal(p.applyEvent(durable[0]), 'duplicate');
    assert.equal(p.applyEvent(durable[2]), 'gap');
});

test('after a gap the cursor stays put, so a replay from it restores everything in order', () => {
    const fx = load('turn_completed');
    const durable = fx.events.filter(e => e.seq !== null);
    const p = new Projection();
    p.applyAttach(fx.attach);
    p.applyEvent(durable[0]);
    const cursor = p.seq;
    assert.equal(p.applyEvent(durable[3]), 'gap');
    assert.equal(p.seq, cursor);
    const replayed = durable.filter(e => e.seq! > cursor);
    const results = p.applyAttach({ epoch: fx.attach.epoch, seq: durable.at(-1)!.seq!, mode: 'replay', events: replayed, streams: [] });
    assert.ok(results.every(r => r === 'applied'));
    const conv = p.loaded.get(fx.expect.conversation_id)!;
    assert.equal(conv.messages.at(-1)!.content, fx.expect.reply);
});

test('a delta that skips a chunk marks the stream stale', () => {
    const fx = load('turn_completed');
    const p = new Projection();
    p.applyAttach(fx.attach);
    const deltas = fx.events.filter(e => e.type === 'message.delta');
    for (const e of fx.events) {
        if (e === deltas[1]) continue; // drop the second delta
        if (e.type === 'message.completed' && (e.payload.message as { role: string }).role === 'assistant') break;
        p.applyEvent(e);
    }
    assert.equal(p.streamFor(fx.expect.conversation_id)?.stale, true);
});

test('deleting a conversation removes it everywhere', () => {
    const fx = load('turn_completed');
    const p = replay(fx);
    p.applyEvent({ ...fx.events[0], seq: p.seq + 1, type: 'conversation.deleted', payload: { conversation_id: fx.expect.conversation_id } });
    assert.equal(p.conversations.size, 0);
    assert.equal(p.loaded.size, 0);
});

function ev<K extends KnownEventType>(seq: number, type: K, conversationId: string, payload: EventPayloadMap[K]): Envelope {
    return {
        v: 2, type, event_id: `e${seq}`, epoch: 'ep', at: '', required: false, seq, conversation_id: conversationId,
        task_id: null, payload,
    } as Envelope;
}

function summary(id: string) {
    return { id, title: id, created_at: 1, updated_at: 1 };
}

function message(id: string, conversationId: string, content: string) {
    return {
        id,
        conversation_id: conversationId,
        task_id: null,
        role: 'assistant' as const,
        content,
        thinking: null,
        metadata: {},
        created_at: 2,
    };
}

test('a replay skips events of deleted conversations without losing the ones after them', () => {
    const p = new Projection();
    p.applyAttach({ epoch: 'ep', seq: 10, mode: 'snapshot', snapshot: { conversations: [summary('b')] }, streams: [] });
    // Events 11-13 belonged to conversation "a", deleted while we were away: the runtime dropped
    // them, so the replay jumps from 10 to 14.
    p.applyAttach({ epoch: 'ep', seq: 15, mode: 'replay', streams: [], events: [
        ev(14, 'conversation.deleted', 'a', { conversation_id: 'a' }),
        ev(15, 'conversation.created', 'c', { conversation: summary('c') }),
    ] });
    assert.equal(p.seq, 15);
    assert.deepEqual([...p.conversations.keys()].sort(), ['b', 'c']);
    assert.equal(p.applyEvent(ev(16, 'message.completed', 'c', { message: message('m1', 'c', 'hi') })), 'applied');
    assert.deepEqual(p.loaded.get('c')?.messages.map(m => m.content), ['hi']);
});

test('a conversation reply overtaken by a newer event for it is refused, so the caller fetches again', () => {
    const p = new Projection();
    p.applyAttach({ epoch: 'ep', seq: 5, mode: 'snapshot', snapshot: { conversations: [summary('a')] }, streams: [] });
    // The reply was built at seq 5, but event 6 for "a" was applied (skipped: not loaded) before it arrived.
    assert.equal(p.applyEvent(ev(6, 'message.completed', 'a', { message: message('m2', 'a', 'new') })), 'applied');
    const stale = { epoch: 'ep', seq: 5, conversation: summary('a'), messages: [message('m1', 'a', 'old')], tasks: [], streams: [] };
    assert.equal(p.applyConversation(stale), false);
    assert.equal(p.loaded.has('a'), false);
    const fresh = { ...stale, seq: 6, messages: [message('m1', 'a', 'old'), message('m2', 'a', 'new')] };
    assert.equal(p.applyConversation(fresh), true);
    assert.deepEqual(p.loaded.get('a')?.messages.map(m => m.content), ['old', 'new']);
});

test('a stale stream reports a gap only once, not on every subsequent delta', () => {
    const fx = load('turn_completed');
    const p = new Projection();
    p.applyAttach(fx.attach);
    const deltas = fx.events.filter(e => e.type === 'message.delta');
    assert.ok(deltas.length >= 3);
    const results: string[] = [];
    for (const e of fx.events) {
        if (e === deltas[1]) continue;
        if (e.type === 'message.completed' && (e.payload.message as { role: string }).role === 'assistant') break;
        const r = p.applyEvent(e);
        if (e.type === 'message.delta') results.push(r);
    }
    assert.equal(results.filter(r => r === 'gap').length, 1);
    assert.equal(p.streamFor(fx.expect.conversation_id)?.stale, true);
});

test('a stale conversation reply is also refused when the conversation was already loaded', () => {
    const p = new Projection();
    p.applyAttach({ epoch: 'ep', seq: 5, mode: 'snapshot', snapshot: { conversations: [summary('a')] }, streams: [] });
    const initial = { epoch: 'ep', seq: 5, conversation: summary('a'), messages: [message('m1', 'a', 'first')], tasks: [], streams: [] };
    assert.equal(p.applyConversation(initial), true);
    assert.equal(p.applyEvent(ev(6, 'message.completed', 'a', { message: message('m2', 'a', 'second') })), 'applied');
    // A late reply built at seq 5 must not clobber the newer state already applied at seq 6.
    assert.equal(p.applyConversation(initial), false);
    assert.deepEqual(p.loaded.get('a')?.messages.map(m => m.content), ['first', 'second']);
});

test('WAITING_RESOURCE is surfaced by waitingTask and labelled Paused', () => {
    const p = new Projection();
    p.applyAttach({ epoch: 'ep', seq: 1, mode: 'snapshot', snapshot: { conversations: [summary('a')] }, streams: [] });
    const task = { id: 't1', conversation_id: 'a', input_message_id: 'm1', state: 'WAITING_RESOURCE' as const,
        error: null, created_at: 1, updated_at: 1 };
    assert.equal(p.applyConversation({ epoch: 'ep', seq: 1, conversation: summary('a'), messages: [], tasks: [task], streams: [] }), true);
    assert.equal(p.waitingTask('a')?.id, 't1');
    assert.equal(activeLabel('WAITING_RESOURCE'), 'Paused');
});

test('IPC-101: malformed known event payloads are ignored without advancing projection seq', () => {
    const p = new Projection();
    p.applyAttach({ epoch: 'ep', seq: 5, mode: 'snapshot', snapshot: { conversations: [summary('a')] }, streams: [] });
    const bad = {
        v: 2, type: 'message.completed', event_id: 'e6', epoch: 'ep', at: '', required: false,
        seq: 6, conversation_id: 'a', task_id: null, payload: { message: null },
    } as unknown as Envelope;
    assert.equal(p.applyEvent(bad), 'ignored');
    assert.equal(p.seq, 5);
    // An unknown optional event still advances seq cleanly.
    const optional = {
        v: 2, type: 'future.event', event_id: 'e6b', epoch: 'ep', at: '', required: false,
        seq: 6, conversation_id: 'a', task_id: null, payload: {},
    } as unknown as Envelope;
    assert.equal(p.applyEvent(optional), 'applied');
    assert.equal(p.seq, 6);
});
