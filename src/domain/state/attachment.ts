/**
 * What goes with the next message: "Ask about this" (§18.4), the focused window's title and the
 * selected text, or what was dropped on Mei's button (decision 0027), files or text. Pure, so the
 * clipping, the merging and the chip's wording are tested without the Shell.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import { AttachmentLimits } from '../contracts/constants.js';
import type { Attachment } from '../contracts/protocol.js';

/** The runtime refuses more (`mei.protocol`). */
export const MAX_ATTACHMENT_CHARS = AttachmentLimits.MAX_CHARS;
export const MAX_DROPPED_FILES = AttachmentLimits.MAX_DROPPED_FILES;
const MAX_PATH_CHARS = AttachmentLimits.MAX_PATH_CHARS;
const MAX_TITLE_CHARS = AttachmentLimits.MAX_TITLE_CHARS;
const MAX_APP_CHARS = AttachmentLimits.MAX_APP_CHARS;
const PREVIEW_CHARS = AttachmentLimits.PREVIEW_CHARS;

/** What the drop window (shell/dropWindow.ts) took from a drag: local files, or text. */
export type Drop = { kind: 'files'; paths: string[] } | { kind: 'text'; text: string };

/** Maximum serialized JSON line length accepted from the drop helper (PERF-104). */
export const MAX_DROP_LINE_BYTES = MAX_ATTACHMENT_CHARS * 4 + 16_384;

/** Truncate to at most `maxChars` UTF-16 code units without splitting a surrogate pair (PERF-104). */
export function clipUnicode(text: string, maxChars: number): string {
    if (maxChars <= 0) return '';
    if (text.length <= maxChars) return text;
    let end = maxChars;
    const code = text.charCodeAt(end - 1);
    if (code >= 0xd800 && code <= 0xdbff) end--;
    return text.slice(0, end);
}

/** Null when there is nothing to attach: no window title and no selected text. */
export function makeAttachment(appId: string, windowTitle: string, text: string): Attachment | null {
    const title = clipUnicode(windowTitle.trim(), MAX_TITLE_CHARS);
    const selected = text.trim() ? clipUnicode(text, MAX_ATTACHMENT_CHARS) : '';
    if (!title && !selected) return null;
    return { kind: 'selection', app_id: clipUnicode(appId, MAX_APP_CHARS), window_title: title, text: selected };
}

/**
 * The attachment after a drop: files join files already attached (each once, up to what the runtime
 * accepts); text, or files after something else, takes its place. A drop with nothing usable in it
 * leaves things as they were.
 */
export function withDrop(current: Attachment | null, drop: Drop): Attachment | null {
    if (drop.kind === 'text') {
        const text = drop.text.trim() ? clipUnicode(drop.text, MAX_ATTACHMENT_CHARS) : '';
        return text ? { kind: 'text', app_id: '', window_title: '', text } : current;
    }
    const earlier = current?.kind === 'files' ? current.paths ?? [] : [];
    const paths = [...new Set([...earlier, ...drop.paths.filter(isLocalPath)])].slice(0, MAX_DROPPED_FILES);
    if (paths.length === earlier.length) return current;
    return { kind: 'files', app_id: '', window_title: '', text: '', paths };
}

/** What the chip above the message box, and the sent message, say was attached. */
export function attachmentLabel(attachment: Attachment): string {
    if (attachment.kind === 'files') return `Attached: ${filesLabel(attachment.paths ?? [])}`;
    const where = attachment.kind === 'text' ? ''
        : attachment.window_title || attachment.app_id.replace(/\.desktop$/, '') || 'a window';
    const preview = attachment.text.replace(/\s+/g, ' ').trim();
    if (!preview) return `About: ${where}`;
    const clipped = preview.length > PREVIEW_CHARS ? `${clipUnicode(preview, PREVIEW_CHARS - 1).trimEnd()}…` : preview;
    return where ? `About: ${where} — “${clipped}”` : `About: “${clipped}”`;
}

function filesLabel(paths: string[]): string {
    const names = paths.map(p => p.slice(p.lastIndexOf('/') + 1) || p);
    if (names.length <= 2) return names.join(', ');
    return `${names[0]} and ${names.length - 1} more`;
}

/** Whether there is something to open on the large page: files, or text (not a bare window title). */
export function canOpen(attachment: Attachment): boolean {
    return attachment.kind === 'files' ? (attachment.paths ?? []).length > 0 : attachment.text.trim() !== '';
}

/** The large page's title for attached text: where it came from. */
export function attachmentTitle(attachment: Attachment): string {
    if (attachment.kind === 'text') return 'Dropped text';
    return attachment.window_title || attachment.app_id.replace(/\.desktop$/, '') || 'Selected text';
}

/** The attachment stored with a sent message, if it has one. */
export function attachmentOf(metadata: Record<string, unknown>): Attachment | null {
    const a = metadata.attachment as Attachment | undefined;
    return a && typeof a === 'object' ? a : null;
}

/** One line from the drop window to the Shell: what was dropped. */
export function encodeDrop(drop: Drop): string {
    return JSON.stringify(drop);
}

/** The drop window's line, checked: it is another process, so nothing is taken on trust. */
export function decodeDrop(line: string): Drop | null {
    if (line.length > MAX_DROP_LINE_BYTES) return null;
    let value: unknown;
    try {
        value = JSON.parse(line);
    } catch {
        return null;
    }
    if (!value || typeof value !== 'object') return null;
    const { kind, paths, text } = value as Record<string, unknown>;
    if (kind === 'text' && typeof text === 'string') return { kind, text: clipUnicode(text, MAX_ATTACHMENT_CHARS) };
    if (kind === 'files' && Array.isArray(paths) && paths.every(p => typeof p === 'string'))
        return { kind, paths: paths.filter(isLocalPath).slice(0, MAX_DROPPED_FILES) };
    return null;
}

/** As the runtime accepts them: absolute and normalized (no `.`, `..`, `//` or trailing `/`), no NUL. */
function isLocalPath(path: string): boolean {
    if (!path.startsWith('/') || path.length > MAX_PATH_CHARS || path.includes('\0')) return false;
    return path === '/' || path.split('/').slice(1).every(part => part !== '' && part !== '.' && part !== '..');
}

const NEW_CHAT_DRAFT_KEY = '__new__';
const MAX_DRAFT_CONVERSATIONS = 50;

/**
 * Per-conversation pending draft attachments (UI-03).
 * Isolates drafts by conversation ID so switching conversations via History, notifications,
 * New chat, or Live never leaks a draft attachment into a different conversation.
 */
export class DraftAttachmentStore {
    private readonly _drafts = new Map<string, Attachment>();

    private _key(conversationId: string | null): string {
        return conversationId ?? NEW_CHAT_DRAFT_KEY;
    }

    get(conversationId: string | null): Attachment | null {
        return this._drafts.get(this._key(conversationId)) ?? null;
    }

    set(conversationId: string | null, attachment: Attachment | null): void {
        const key = this._key(conversationId);
        if (!attachment) {
            this._drafts.delete(key);
            return;
        }
        if (!this._drafts.has(key) && this._drafts.size >= MAX_DRAFT_CONVERSATIONS) {
            const oldest = this._drafts.keys().next().value;
            if (oldest !== undefined) this._drafts.delete(oldest);
        }
        this._drafts.set(key, attachment);
    }

    clear(conversationId: string | null): void {
        this._drafts.delete(this._key(conversationId));
    }

    clearIfSame(conversationId: string | null, expected: Attachment | null): boolean {
        if (!expected) return false;
        const key = this._key(conversationId);
        if (this._drafts.get(key) !== expected) return false;
        this._drafts.delete(key);
        return true;
    }

    deleteConversation(conversationId: string): void {
        this._drafts.delete(conversationId);
    }
}
