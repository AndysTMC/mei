/**
 * Per-conversation composer text and attachment draft isolation (UI-03, UX-101).
 *
 * Pure TypeScript presenter with zero Shell/GJS imports so switching chats preserves unsent
 * drafts and attachments per conversation without leaking across threads.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type { Attachment } from '../../domain/contracts/protocol.js';
import { DraftAttachmentStore, withDrop, type Drop } from '../../domain/state/attachment.js';

export class DraftPresenter {
    private readonly _attachments = new DraftAttachmentStore();
    private readonly _text = new Map<string | null, string>();

    saveText(conversationId: string | null, text: string): void {
        if (text) this._text.set(conversationId, text);
        else this._text.delete(conversationId);
    }

    getText(conversationId: string | null): string {
        return this._text.get(conversationId) ?? '';
    }

    clearText(conversationId: string | null): void {
        this._text.delete(conversationId);
    }

    getAttachment(conversationId: string | null): Attachment | null {
        return this._attachments.get(conversationId);
    }

    setAttachment(conversationId: string | null, attachment: Attachment | null): void {
        this._attachments.set(conversationId, attachment);
    }

    applyDrop(conversationId: string | null, drop: Drop): Attachment | null {
        const next = withDrop(this._attachments.get(conversationId), drop);
        this._attachments.set(conversationId, next);
        return next;
    }

    clearAttachment(conversationId: string | null): void {
        this._attachments.clear(conversationId);
    }

    clearAttachmentIfSame(conversationId: string | null, expected: Attachment | null): void {
        this._attachments.clearIfSame(conversationId, expected);
    }

    clearNewChat(): void {
        this._text.delete(null);
        this._attachments.clear(null);
    }

    deleteConversation(conversationId: string): void {
        this._attachments.deleteConversation(conversationId);
        this._text.delete(conversationId);
    }
}
