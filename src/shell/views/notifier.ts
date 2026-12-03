/**
 * Mei's notifications in the Shell's message tray: one per conversation at a time (a newer one
 * replaces it), and clicking one opens that conversation. Approvals aren't answered from here
 * (§18.2): "Review" only opens the card.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as MessageTray from 'resource:///org/gnome/shell/ui/messageTray.js';

import type { Notice } from '../../domain/state/notices.js';

const ICON = 'dialog-information-symbolic';

export class TaskNotifier {
    private _source: MessageTray.Source | null = null;
    private readonly _shown = new Map<string, MessageTray.Notification>();
    private _sessionSignal: number;
    private _destroyed = false;

    constructor(private readonly _open: (conversationId: string) => void) {
        this._sessionSignal = Main.sessionMode.connect('updated', () => {
            // Clear any unlocked rich notifications the moment the screen locks so private details never linger.
            if (!this._destroyed && Main.sessionMode.isLocked) this._clearAll();
        });
    }

    notify(notice: Notice): void {
        if (this._destroyed) return;
        this._shown.get(notice.conversationId)?.destroy(MessageTray.NotificationDestroyedReason.REPLACED);
        const locked = Main.sessionMode.isLocked;
        const source = this._ensureSource();
        const notification = new MessageTray.Notification({
            source,
            title: notice.title,
            // Preserve rich unlocked notifications (ADR 0013), but never expose prompt-derived titles or details on the lock screen.
            body: locked ? 'Open Mei after unlocking.' : notice.body,
        });
        notification.connect('activated', () => this._open(notice.conversationId));
        notification.connect('destroy', () => {
            if (this._shown.get(notice.conversationId) === notification) this._shown.delete(notice.conversationId);
        });
        if (notice.review && !locked) notification.addAction('Review', () => this._open(notice.conversationId));
        this._shown.set(notice.conversationId, notification);
        source.addNotification(notification);
    }

    /** The notification shown for this conversation, if any (the dev-build test hooks click it). */
    shownFor(conversationId: string): MessageTray.Notification | null {
        return this._shown.get(conversationId) ?? null;
    }

    /** The person is looking at this conversation now: its notification has done its job. */
    dismiss(conversationId: string): void {
        this._shown.get(conversationId)?.destroy(MessageTray.NotificationDestroyedReason.DISMISSED);
    }

    destroy(): void {
        if (this._destroyed) return;
        this._destroyed = true;
        if (this._sessionSignal) {
            Main.sessionMode.disconnect(this._sessionSignal);
            this._sessionSignal = 0;
        }
        this._clearAll();
    }

    private _clearAll(): void {
        this._source?.destroy(MessageTray.NotificationDestroyedReason.SOURCE_CLOSED);
        this._source = null;
        this._shown.clear();
    }

    /** The tray destroys a source once its last notification goes, so it is made again when needed. */
    private _ensureSource(): MessageTray.Source {
        if (this._source) return this._source;
        const source = new MessageTray.Source({ title: 'Mei', iconName: ICON });
        source.connect('destroy', () => {
            if (this._source === source) this._source = null;
        });
        Main.messageTray.add(source);
        this._source = source;
        return source;
    }
}
