/**
 * Voice lifecycle presenter for the Shell popup (Live conversation, dictation, Read aloud,
 * loudness bars, and conversation-scoped Live attachments, VOI-101).
 *
 * Pure TypeScript over a narrow host interface so voice state transitions and attachment
 * ownership rules can be verified directly in Node unit tests.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import type {
    Attachment, Envelope, EventEnvelope, VoiceStateName, VoiceStatusReply,
} from '../../domain/contracts/protocol.js';
import type { VoiceView } from '../../domain/state/voice.js';

export interface VoiceErrorLike {
    readonly code?: string;
    readonly message: string;
}

export interface VoicePresenterHost {
    readonly destroyed: boolean;
    readonly currentConversation: string | null;
    readonly popupOpen: boolean;
    call<T = Record<string, unknown>>(method: string, args?: object): Promise<T>;
    getDraftAttachment(conversationId: string | null): Attachment | null;
    clearDraftAttachment(conversationId: string | null): void;
    showAttachment(attachment: Attachment | null): void;
    showVoice(voice: VoiceView): void;
    dictateText(text: string, final: boolean, raw: string): void;
    voiceLevel(source: 'mic' | 'mei', levels: number[], stepMs: number): void;
    setReading(messageId: string | null): void;
    hideVoiceError(): void;
    showVoiceUnavailable(message: string): void;
    showFailure(error: VoiceErrorLike): void;
    openPopup(): void;
    loadChat(conversationId: string): void;
    notifyStateChanged(): void;
    logDebug(message: string): void;
}

export class VoicePresenter {
    private _voice: VoiceView = { state: 'off', note: '', transcript: '', dictating: false };
    private _seq = 0;
    /** Conversation bound to the active Live voice session (null for a fresh chat before first submit). */
    private _voiceConversation: string | null = null;
    /** Which conversation's attachment is currently held by the runtime for Live voice, or undefined if none (VOI-101). */
    private _voiceAttachmentConv: string | null | undefined = undefined;
    /** The reply Read aloud is reading (decision 0030), or none. */
    private _reading: string | null = null;

    constructor(private readonly _host: VoicePresenterHost) {}

    get view(): VoiceView {
        return this._voice;
    }

    get state(): VoiceStateName {
        return this._voice.state;
    }

    get reading(): string | null {
        return this._reading;
    }

    destroy(): void {
        this._seq++;
    }

    /** Talking with Mei (not dictating): listening, thinking, speaking, or paused for another app. */
    talking(): boolean {
        return !this._voice.dictating && ['listening', 'thinking', 'speaking', 'paused'].includes(this._voice.state);
    }

    /** Mei is working on something the person asked out loud (not dictation). */
    answeringByVoice(): boolean {
        return !this._voice.dictating && ['thinking', 'speaking'].includes(this._voice.state);
    }

    /** The voice shortcut: talk (until 30 s pass with nothing said); while listening, send or stop. */
    listenShortcut(): void {
        this._listen(false, 'shortcut');
    }

    /** The voice button: talk with Mei until closed; while thinking/speaking/paused, close. */
    toggle(): void {
        if (['thinking', 'speaking', 'paused'].includes(this._voice.state) && !this._voice.dictating) this.stop();
        else this._listen(false, 'button');
    }

    /** The mic button: dictate into the message box across pauses; press again to stop. */
    dictate(): void {
        this._listen(true, 'button');
    }

    /** A reply's Read aloud (decision 0030): read it out on its own; press again to stop. */
    readAloud(messageId: string, text: string): void {
        const method = this._reading === messageId ? 'VoiceStopReading' : 'VoiceReadAloud';
        this._host.call(method, method === 'VoiceReadAloud' ? { message_id: messageId, text } : {})
            .catch((e: VoiceErrorLike) => this._host.showFailure(e));
    }

    stop(): void {
        this._host.call('VoiceStop', {}).catch((e: VoiceErrorLike) => this._host.showFailure(e));
    }

    /** Synchronize the current conversation's attachment chip and Live voice attachment ownership (VOI-101). */
    syncAttachment(): void {
        const current = this._host.currentConversation;
        const attachment = this._host.getDraftAttachment(current);
        this._host.showAttachment(attachment);
        if (this.talking()) {
            // Only forward attachments to Live when viewing the same conversation Live is bound to (VOI-101).
            if (current === this._voiceConversation) {
                if (attachment !== null || this._voiceAttachmentConv !== undefined) {
                    this._attachToVoice(attachment, attachment !== null ? current : undefined);
                }
            } else if (this._voiceAttachmentConv !== undefined) {
                this._attachToVoice(null, undefined);
            }
        } else if (attachment === null && this._voiceAttachmentConv !== undefined) {
            this._attachToVoice(null, undefined);
        }
    }

    async loadStatus(): Promise<void> {
        const seq = ++this._seq;
        try {
            const status = await this._host.call<VoiceStatusReply>('VoiceStatus');
            if (seq !== this._seq || this._host.destroyed) return;
            this._voice = {
                state: status.state, note: status.note, transcript: '', dictating: Boolean(status.dictating),
            };
            this._reading = status.reading_message_id ?? null;
            this._host.setReading(this._reading);
        } catch (e) {
            if (seq !== this._seq || this._host.destroyed) return;
            this._host.logDebug(`VoiceStatus: ${(e as Error).message}`);
            this._voice = { state: 'off', note: '', transcript: '', dictating: false };
            this._reading = null;
            this._host.setReading(null);
        }
        this._host.showVoice(this._voice);
        this._host.notifyStateChanged();
    }

    /** Handle any `voice.*` runtime event; returns true if handled. */
    handleEvent(event: Envelope): boolean {
        if (event.type === 'voice.state' || event.type === 'voice.partial') {
            this._onVoiceStateOrPartial(event as EventEnvelope<'voice.state' | 'voice.partial'>);
            return true;
        }
        if (event.type === 'voice.level') {
            const p = event.payload;
            const levels = Array.isArray(p.levels) ? p.levels.filter((x): x is number => typeof x === 'number') : [];
            this._host.voiceLevel(p.source === 'mei' ? 'mei' : 'mic', levels, Number(p.step_ms) || 25);
            return true;
        }
        if (event.type === 'voice.reading') {
            this._seq++;
            const id = String(event.payload.message_id ?? '');
            if (event.payload.reading) this._reading = id;
            else if (this._reading === id) this._reading = null;
            this._host.setReading(this._reading);
            return true;
        }
        return false;
    }

    private _listen(dictate: boolean, by: 'shortcut' | 'button'): void {
        this._host.hideVoiceError();
        const starting = !['listening', 'paused'].includes(this._voice.state);
        if (starting) {
            this._voice = { ...this._voice, dictating: dictate };
            if (!dictate) this._voiceConversation = this._host.currentConversation;
        }
        this._host.call<VoiceStatusReply>('VoiceListen', {
            conversation_id: this._host.currentConversation, dictate, by,
        }).catch((e: VoiceErrorLike) => {
            if (this._host.destroyed) return;
            this._voice = { ...this._voice, dictating: false };
            this._host.showVoice(this._voice);
            if (e.code !== 'Unavailable') {
                this._host.showFailure(e);
                return;
            }
            this._host.showVoiceUnavailable(e.message);
        });
    }

    private _attachToVoice(
        attachment: Attachment | null,
        ownerConv: string | null | undefined,
    ): void {
        this._voiceAttachmentConv = attachment !== null ? ownerConv : undefined;
        this._host.call('VoiceAttach', { attachment })
            .catch((e: VoiceErrorLike) => this._host.showFailure(e));
    }

    private _onVoiceStateOrPartial(event: EventEnvelope<'voice.state' | 'voice.partial'>): void {
        this._seq++;
        if (event.type === 'voice.partial') {
            const p = event.payload;
            if (p.dictation) {
                const text = String(p.text ?? '');
                this._host.dictateText(text, Boolean(p.final), typeof p.raw === 'string' ? p.raw : text);
            } else {
                this._voice = { ...this._voice, transcript: String(p.text ?? '') };
            }
        } else {
            const p = event.payload;
            const { state } = p;
            const conversation = p.conversation_id ?? null;
            if (state === 'listening' && this._voice.state !== 'listening') this._voice.transcript = '';
            if (state === 'speaking' && this._voice.state === 'thinking' && !this._host.popupOpen) this._host.openPopup();
            const dictating = typeof p.dictating === 'boolean' ? p.dictating : this._voice.dictating;
            const wasTalking = this.talking();
            this._voice = { ...this._voice, state, note: String(p.note ?? ''), dictating };
            this._voiceConversation = conversation;
            const current = this._host.currentConversation;
            const currentAttachment = this._host.getDraftAttachment(current);
            if (this.talking() && !wasTalking && currentAttachment && this._voiceAttachmentConv === undefined
                && current === this._voiceConversation) {
                this._attachToVoice(currentAttachment, current);
            }
            if (!this.talking() && wasTalking) this._voiceAttachmentConv = undefined;
            if (state === 'thinking' && this._voiceAttachmentConv !== undefined) {
                const consumedConv = this._voiceAttachmentConv;
                this._voiceAttachmentConv = undefined;
                this._host.clearDraftAttachment(consumedConv);
                if (current === consumedConv) this._host.showAttachment(null);
            }
            if (state === 'thinking' && conversation && conversation !== current) this._host.loadChat(conversation);
            if (state === 'idle' || state === 'off' || state === 'unavailable') {
                this._voice = { ...this._voice, transcript: '' };
            }
            if (state === 'idle' || state === 'listening') this._host.hideVoiceError();
        }
        this._host.showVoice(this._voice);
        this._host.notifyStateChanged();
    }
}
