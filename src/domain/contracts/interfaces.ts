/**
 * Explicit TypeScript OOP contracts separating Mei's pure domain from Gio/D-Bus adapters,
 * GNOME Shell UI views, and GTK4/Adwaita preferences.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type { ApprovalScope, InputAnswer, Picture } from './protocol.js';

/** Lifecycle contract for any object owning timers, GObject signals, or D-Bus handles. */
export interface Disposable {
    destroy(): void;
}

export type ConnectionStatus = 'connecting' | 'connected' | 'unavailable' | 'incompatible';

export interface TransportCallOptions {
    /** Override default D-Bus RPC timeout for slow network or user-interactive calls. */
    timeoutMs?: number;
}

/** Toolkit-neutral base contract for LargePage content and file viewers (Strategy pattern). */
export interface FileViewer extends Disposable {
    readonly title: string;
    readonly actor: unknown;
    readonly actions: unknown[];
}

/** Typed delegate contract implemented by the Shell wiring and consumed by `ChatPopup`. */
export interface PopupDelegate {
    onSend(text: string): void;
    onCancel(): void;
    onOpenSettings(): void;
    onToggleExpand(isExpanded: boolean): void;
    onOpenStateChanged(isOpen: boolean): void;
    onReload(taskId: string): void;
    onReadAloud(messageId: string, text: string): void;
    onNewChat(): void;
    onHistoryRequested(): void;
    onLoadChat(id: string): void;
    onDeleteChat(id: string): void;
    onApprove(approvalId: string, scope: ApprovalScope): void;
    onDeny(approvalId: string): void;
    onDenyWith(approvalId: string, text: string): void;
    onAnswer(requestId: string, value: InputAnswer): void;
    onResume(taskId: string): Promise<boolean> | void;
    onStopTask(taskId: string): void;
    onKeepMemory(memoryId: string): Promise<boolean> | void;
    onForgetMemory(memoryId: string): Promise<boolean> | void;
    onDictate(): void;
    onVoice(): void;
    onScreen(): void;
    onRemoveAttachment(): void;
    onOpenWork(taskId: string): void;
    onPauseTask(taskId: string): Promise<boolean> | void;
    onStopWork(taskId: string): void;
    findPicture(taskId: string, actionId: string): Promise<Picture | null>;
}
