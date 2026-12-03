/**
 * Work-page, screen-picture cache, PDF viewer RPC, and pause/resume/stop presenter (decision 0034).
 *
 * Pure TypeScript over a narrow host interface so bounded picture caching, work-page refreshes,
 * and task pause/resume flows are directly unit-testable in Node.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import { TimelineLimits } from '../../domain/contracts/constants.js';
import type { TransportCallOptions } from '../../domain/contracts/interfaces.js';
import type { LatestPictureReply, PdfInfoReply, PdfPageReply, Picture } from '../../domain/contracts/protocol.js';
import type { LoadedConversation } from '../../domain/state/projection.js';
import { workView, type WorkView } from '../../domain/state/timeline.js';

export interface WorkPresenterHost {
    readonly destroyed: boolean;
    readonly currentConversation: string | null;
    readonly workTaskId: string | null;
    readonly workPicture: string | null;
    readonly isDev: boolean;
    loadedConversation(id: string): LoadedConversation | undefined;
    nextCommandId(): string;
    call<T = Record<string, unknown>>(method: string, args?: object, options?: TransportCallOptions): Promise<T>;
    showWork(view: WorkView): void;
    showWorkPicture(picture: Picture): void;
    hideError(): void;
    retryInteraction(): void;
    showFailure(error: unknown): void;
    logWarn(message: string): void;
}

export class WorkPresenter {
    /** Pictures of the screen already looked up, bounded FIFO by action id. */
    private readonly _pictures = new Map<string, Picture>();
    /** Dev-build test hooks only: a picture to show as the latest when no screen session exists. */
    debugPicture: Picture | null = null;

    /** The runtime draws PDF pages for the viewer: the Shell has no Poppler. */
    readonly pdfPages: {
        info: (path: string) => Promise<PdfInfoReply>;
        page: (path: string, page: number, width: number) => Promise<PdfPageReply>;
    };

    constructor(private readonly _host: WorkPresenterHost) {
        this.pdfPages = {
            info: (path: string) => this._host.call<PdfInfoReply>('PdfInfo', { path }, { timeoutMs: 30_000 }),
            page: (path: string, page: number, width: number) =>
                this._host.call<PdfPageReply>('PdfPage', { path, page, width }, { timeoutMs: 30_000 }),
        };
    }

    /** In dev-build tests, the test's picture stands for the latest one (`debugPicture`). */
    withDebugPicture<T extends { picture: string | null }>(item: T): T {
        return this._host.isDev && this.debugPicture && !item.picture
            ? { ...item, picture: this.debugPicture.action_id }
            : item;
    }

    /** The work page for `taskId` of the current conversation, with its latest picture. */
    openWork(taskId: string): void {
        const current = this._host.currentConversation;
        const conv = current ? this._host.loadedConversation(current) : undefined;
        const view = conv ? workView(conv, taskId) : null;
        if (!view) return;
        this._host.showWork(this.withDebugPicture(view));
        void this.showWorkPicture();
    }

    /** The newest picture a task kept; cached up to `TimelineLimits.MAX_PICTURES_CACHE`. */
    async findPicture(taskId: string, actionId: string): Promise<Picture | null> {
        if (this._host.isDev && this.debugPicture) return this.debugPicture;
        const known = this._pictures.get(actionId);
        if (known) return known;
        const current = this._host.currentConversation;
        if (!current) return null;
        const reply = await this._host.call<LatestPictureReply>('LatestPicture',
            { conversation_id: current, task_id: taskId });
        if (reply.picture) {
            if (this._pictures.size >= TimelineLimits.MAX_PICTURES_CACHE) {
                const oldest = this._pictures.keys().next().value;
                if (oldest) this._pictures.delete(oldest);
            }
            this._pictures.set(reply.picture.action_id, reply.picture);
        }
        return reply.picture;
    }

    /** Refresh an open work page when its task receives new events or a newer picture. */
    refreshWork(): void {
        const taskId = this._host.workTaskId;
        const current = this._host.currentConversation;
        const conv = current ? this._host.loadedConversation(current) : undefined;
        const view = taskId && conv ? workView(conv, taskId) : null;
        if (!view) return;
        this._host.showWork(this.withDebugPicture(view));
        if (view.picture !== this._host.workPicture || (this._host.isDev && this.debugPicture)) {
            void this.showWorkPicture();
        }
    }

    async showWorkPicture(): Promise<void> {
        const taskId = this._host.workTaskId;
        const current = this._host.currentConversation;
        const conv = current ? this._host.loadedConversation(current) : undefined;
        const found = taskId && conv ? workView(conv, taskId) : null;
        const view = found ? this.withDebugPicture(found) : null;
        if (!view?.picture) return;
        try {
            const picture = await this.findPicture(view.taskId, view.picture);
            if (!this._host.destroyed && picture && this._host.workTaskId === view.taskId) {
                this._host.showWorkPicture(picture);
            }
        } catch (e) {
            if (!this._host.destroyed) this._host.logWarn(`LatestPicture: ${(e as Error).message}`);
        }
    }

    /** A task paused while the person used the computer: go on now. */
    resume(taskId: string): Promise<boolean> {
        this._host.hideError();
        return this._host.call('Resume', { command_id: this._host.nextCommandId(), task_id: taskId })
            .then(() => !this._host.destroyed)
            .catch((e: unknown) => {
                if (!this._host.destroyed) {
                    this._host.retryInteraction();
                    this._host.showFailure(e);
                }
                return false;
            });
    }

    /** The work page's Pause: no further act until Go on (Resume). Returns whether accepted (UI-02). */
    pause(taskId: string): Promise<boolean> {
        return this._host.call('Pause', { command_id: this._host.nextCommandId(), task_id: taskId })
            .then(() => !this._host.destroyed)
            .catch((e: unknown) => {
                this._host.showFailure(e);
                return false;
            });
    }

    stopTask(taskId: string): void {
        this._host.hideError();
        this._host.call('Cancel', { command_id: this._host.nextCommandId(), task_id: taskId })
            .catch((e: unknown) => {
                if (this._host.destroyed) return;
                this._host.retryInteraction();
                this._host.showFailure(e);
            });
    }
}
