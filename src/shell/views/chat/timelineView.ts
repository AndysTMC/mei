/**
 * Turns the runtime's timeline (domain/state/timeline.ts) into what the message list draws: the
 * requests and replies (each reply with its details), a task's live steps while it runs, and what
 * Mei remembered.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type St from 'gi://St';

import type { Attachment, MessageView } from '../../../domain/contracts/protocol.js';
import type { ReplyDetails, TimelineItem } from '../../../domain/state/timeline.js';
import type { ChatMessageMetadata, ProviderId } from '../../../domain/state/providerTypes.js';
import { activityBlock, memoryCard, type CardActions } from './cards.js';
import { attachmentLabel, attachmentOf, canOpen } from '../../../domain/state/attachment.js';

export interface ListedMessage {
    /** The message's id, where it has one (Read aloud follows it). */
    id?: string;
    role: string;
    content: string;
    thinking?: string;
    metadata?: ChatMessageMetadata;
    /** Plain text above the bubble, e.g. what "Ask about this" attached (never rendered as markdown). */
    note?: string;
    /** What the note names, when it can be opened on the large page. */
    attachment?: Attachment;
    /** A reply's steps and checks, behind its footer's icons. */
    details?: ReplyDetails;
    /** The interrupted task id bound directly to Regenerate (stable across compact & expanded views). */
    resumeTaskId?: string;
}

export type ListedItem =
    /** `index` is the item's place in the timeline; `sig` detects unchanged actors for keyed reuse. */
    | { kind: 'message'; message: ListedMessage; index: number; sig: string }
    | { kind: 'card'; build: () => St.Widget; sig: string };

/** `thumbnail(taskId, actionId)`: the small picture of the screen at the top of a task's steps. */
export function listedItems(items: TimelineItem[], actions: CardActions,
    thumbnail?: (taskId: string, actionId: string) => St.Widget): ListedItem[] {
    return items.map((item, index): ListedItem => {
        if (item.kind === 'message') {
            const message: ListedMessage = {
                ...listedMessage(item.message, item.details),
                resumeTaskId: item.draft ? (item.message.task_id ?? undefined) : undefined,
            };
            const sig = JSON.stringify([
                'm', message.id ?? index, message.role, message.content, message.thinking ?? '',
                message.note ?? '', message.resumeTaskId ?? '', message.metadata ?? null, message.details ?? null,
            ]);
            return { kind: 'message', message, index, sig };
        }
        if (item.kind === 'progress') {
            const { picture, taskId } = item;
            const sig = JSON.stringify(['p', taskId, picture ?? '', item.rows]);
            return {
                kind: 'card',
                sig,
                build: () => activityBlock(item.rows, picture && thumbnail ? thumbnail(taskId, picture) : undefined),
            };
        }
        const m = item.memory;
        const sig = JSON.stringify(['mem', m.id, m.status, m.text, m.provenance, m.sensitivity, m.pinned]);
        return { kind: 'card', sig, build: () => memoryCard(m, actions) };
    });
}

function listedMessage(m: MessageView, details?: ReplyDetails): ListedMessage {
    const meta = m.metadata as Record<string, unknown>;
    const tokens = meta.tokens as { input?: number | null; output?: number | null } | undefined;
    const metadata: ChatMessageMetadata | undefined = m.role !== 'assistant' ? undefined : {
        providerId: (meta.id as ProviderId) || undefined,
        providerLabel: (meta.label as string) || undefined,
        model: (meta.model as string) || undefined,
        durationMs: typeof meta.duration_ms === 'number' ? meta.duration_ms : undefined,
        tokens: tokens ? { inputTokens: tokens.input ?? undefined, outputTokens: tokens.output ?? undefined } : undefined,
        cut: meta.cut === 'length' || meta.cut === 'filtered' ? meta.cut : undefined,
    };
    const attachment = m.role === 'user' ? attachmentOf(meta) : null;
    return { id: m.id, role: m.role, content: m.content, thinking: m.thinking ?? undefined, metadata,
        note: attachment ? attachmentLabel(attachment) : undefined, details,
        attachment: attachment && canOpen(attachment) ? attachment : undefined };
}
