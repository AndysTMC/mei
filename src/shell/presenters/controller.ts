/**
 * Runtime-backed chat orchestrator for the Shell popup.
 *
 * Composes `DraftPresenter` (per-chat drafts & attachments), `VoicePresenter` (Live voice,
 * dictation, Read aloud, VOI-101 attachment scoping), and `WorkPresenter` (work page, screen
 * picture cache, PDF pages, pause/resume/stop) over a single `Projection` and `RuntimeClient`.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import GLib from 'gi://GLib';

import { RuntimeClient, RuntimeError, type ConnectionStatus } from '../../client/dbus/client.js';
import { RuntimeSettings } from '../../client/dbus/settings.js';
import { Logger, Tag } from '../../client/glib/logger.js';
import type { Disposable } from '../../domain/contracts/interfaces.js';
import type {
    ApprovalScope, Attachment, ConversationReply, Envelope, EventEnvelope, InputAnswer, Picture,
    SetupStatusReply, SubmitReply, VoiceStateName,
} from '../../domain/contracts/protocol.js';
import type { Drop } from '../../domain/state/attachment.js';
import { activeLabel, noticeFor, reaction, wantsPerson, type Notice, type Reaction } from '../../domain/state/notices.js';
import { Projection } from '../../domain/state/projection.js';
import { getProviderProfile, resolveProviderId } from '../../domain/state/providers.js';
import { buildTimeline, latestReply, pendingInteraction, type TimelineItem } from '../../domain/state/timeline.js';
import type { ChatPopup, ChatSummary } from '../views/popup/chatPopup.js';
import { DraftPresenter } from './draftPresenter.js';
import { VoicePresenter } from './voicePresenter.js';
import { WorkPresenter } from './workPresenter.js';

const LOAD_ATTEMPTS = 3;
/** Events that change what a conversation shows besides its messages. */
const AGENT_EVENTS = new Set(['action.proposed', 'policy.decided', 'action.started', 'action.updated', 'action.finished',
    'plan.updated', 'approval.requested', 'approval.resolved', 'input.requested', 'input.answered',
    'memory.saved', 'memory.pending_review', 'memory.updated', 'memory.deleted']);
/** Events that put a card in front of the person. */
const ASKS = new Set(['approval.requested', 'input.requested']);
/** Events that change a conversation's task in progress (the history list and indicator show it). */
const TASK_EVENTS = new Set(['task.accepted', 'task.state_changed', 'task.finished']);

export class RuntimeChatController implements Disposable {
    onStateChanged: (() => void) | null = null;
    /** A task finished or needs the person somewhere the popup isn't showing (§18.4). */
    onNotice: ((notice: Notice) => void) | null = null;
    /** Called once when setup was never offered (the extension opens Settings). */
    onSetupNeeded: (() => void) | null = null;
    /** Whether this controller asked for setup to open (read by the dev-build test hooks). */
    setupOffered = false;

    /** Provider settings owned by the runtime; the popup's settings view and prefs read and write these. */
    readonly settings: RuntimeSettings;

    private readonly _projection = new Projection();
    private readonly _client: RuntimeClient;
    private readonly _drafts = new DraftPresenter();
    private readonly _voice: VoicePresenter;
    private readonly _work: WorkPresenter;

    private _current: string | null = null;
    private _status: ConnectionStatus = 'connecting';
    private _statusDetail = '';
    /** Task id of the interrupted draft, which ↻ resumes (stable across compact & expanded views). */
    private _draftTaskId: string | null = null;
    /** Monotonic navigation sequence: stale SubmitInput / GetConversation continuations cannot hijack selection. */
    private _navSeq = 0;

    private _popup!: ChatPopup;
    private _destroyed = false;
    private _setupChecked = false;
    /** The last notice sent, for the dev-build test hooks. */
    private _lastNotice: Notice | null = null;
    private _computerSignal = 0;
    private _saveFailedSignal = 0;

    /** `bridgePath`: where the Shell bridge is exported, offered to the runtime in Hello (§12.6). */
    constructor(bridgePath = '') {
        this._client = new RuntimeClient(() => this._projection.seq, bridgePath);
        this.settings = new RuntimeSettings((method, args) => this._client.call(method, args));
        this._voice = new VoicePresenter({
            get destroyed() { return self._destroyed; },
            get currentConversation() { return self._current; },
            get popupOpen() { return self._popup.isOpen; },
            call: (method, args) => this._client.call(method, args),
            getDraftAttachment: id => this._drafts.getAttachment(id),
            clearDraftAttachment: id => this._drafts.clearAttachment(id),
            showAttachment: attachment => this._popup.showAttachment(attachment),
            showVoice: voice => this._popup.showVoice(voice),
            dictateText: (text, final, raw) => this._popup.dictate(text, final, raw),
            voiceLevel: (source, levels, stepMs) => this._popup.voiceLevel(source, levels, stepMs),
            setReading: id => this._popup.setReading(id),
            hideVoiceError: () => this._popup.hideError('voice'),
            showVoiceUnavailable: message => {
                this._popup.showError(`Voice isn't ready: ${message}`, {
                    source: 'voice',
                    action: { label: 'Set up', run: () => this._popup.openSettings() },
                });
                this._popup.open();
            },
            showFailure: error => this._showFailure(error as RuntimeError),
            openPopup: () => this._popup.open(),
            loadChat: id => this.loadChat(id),
            notifyStateChanged: () => this.onStateChanged?.(),
            logDebug: message => Logger.debug(Tag.Extension, message),
        });
        this._work = new WorkPresenter({
            get destroyed() { return self._destroyed; },
            get currentConversation() { return self._current; },
            get workTaskId() { return self._popup.workTaskId; },
            get workPicture() { return self._popup.workPicture; },
            isDev: __DEV__,
            loadedConversation: id => this._projection.loaded.get(id),
            nextCommandId: () => GLib.uuid_string_random(),
            call: (method, args, options) => this._client.call(method, args, options),
            showWork: view => this._popup.showWork(view),
            showWorkPicture: picture => this._popup.showWorkPicture(picture),
            hideError: () => this._popup.hideError(),
            retryInteraction: () => this._popup.retryInteraction(),
            showFailure: error => this._showFailure(error as RuntimeError),
            logWarn: message => Logger.warn(Tag.Extension, message),
        });
        const self = this;

        this._client.onAttached = reply => {
            if (this._destroyed) return;
            this._projection.applyAttach(reply);
            void this._voice.loadStatus();
            if (this._current && !this._projection.conversations.has(this._current)) {
                // Deleted while detached (e.g. retention sweep or another client): clear stale view.
                this.newChat();
            } else if (reply.mode === 'snapshot' && this._current) {
                void this._loadConversation(this._current, this._navSeq);
            }
            if (this._popup.isShowingHistory) this._popup.refreshHistoryList(this._historyItems());
            this._reloadSettings();
            void this._checkSetup();
            this._render();
        };
        this._client.onEvent = event => {
            if (!this._destroyed) this._onEvent(event);
        };
        this._client.onStatus = (status, detail) => {
            if (this._destroyed) return;
            this._status = status;
            this._statusDetail = detail ?? '';
            if (status === 'connected') this._popup.hideError('connection');
            if (status === 'incompatible') this._popup.showError(detail ?? 'This Mei runtime doesn’t match the extension; update Mei.');
            this.onStateChanged?.();
        };
    }

    get isStreaming(): boolean {
        return this._current !== null && this._projection.activeTask(this._current) !== null;
    }

    get draftTaskId(): string | null {
        return this._draftTaskId;
    }

    /** Whether any conversation has a card waiting on the person (the indicator shows it). */
    get needsAttention(): boolean {
        return this._projection.needsAttention().length > 0;
    }

    /** Whether a task is working in any conversation, shown or not. */
    get isBusy(): boolean {
        return this._projection.anyWorking();
    }

    get currentConversation(): string | null {
        return this._current;
    }

    get voiceState(): VoiceStateName {
        return this._voice.state;
    }

    get debugPicture(): Picture | null {
        return this._work.debugPicture;
    }

    set debugPicture(value: Picture | null) {
        this._work.debugPicture = value;
    }

    get pdfPages() {
        return this._work.pdfPages;
    }

    /** The kill switch's call to the runtime: kill the desktop worker and stop the task using it. */
    stopComputerUse(reason: string): void {
        this._client.call('KillSwitch', { reason })
            .catch((e: RuntimeError) => Logger.warn(Tag.Extension, `Kill switch: ${e.message}`));
    }

    /** The unique bus name the runtime has now, the only caller the Shell bridge serves. */
    get runtimeOwner(): string | null {
        return this._client.owner;
    }

    /** Open the most recently updated conversation, as picking it from the history list would. */
    debugLoadLatest(): void {
        if (!__DEV__) return;
        const latest = this._projection.summaries()[0];
        if (latest) this.loadChat(latest.id);
    }

    /** What the controller believes; for dev-build test hooks. */
    debugState(): Record<string, unknown> {
        if (!__DEV__) return {};
        const stream = this._current ? this._projection.streamFor(this._current) : null;
        const conv = this._current ? this._projection.loaded.get(this._current) : undefined;
        return {
            status: this._status, current: this._current, seq: this._projection.seq, streaming: this.isStreaming,
            messages: conv?.messages.map(m => ({ role: m.role, content: m.content })) ?? [],
            stream: stream ? { text: stream.text, chunk: stream.chunk, stale: stream.stale } : null,
            interrupted: this._current ? this._projection.interruptedTask(this._current)?.draft ?? null : null,
            provider: this.settings.active,
            attachment: this._drafts.getAttachment(this._current),
            voice: this._voice.view,
            setupOffered: this.setupOffered,
            timeline: this._debugTimeline(),
            waiting: this.needsAttention,
            busy: this.isBusy,
            notice: this._lastNotice,
            history: this._historyItems(),
        };
    }

    /** The timeline's kinds, plus what waits on the person and whether the latest reply has its outcome. */
    private _debugTimeline(): string[] {
        const conv = this._current ? this._projection.loaded.get(this._current) : undefined;
        const items = this._timeline();
        const kinds: string[] = items.map(i => i.kind);
        const interaction = conv ? pendingInteraction(conv) : null;
        if (interaction) kinds.push(interaction.kind);
        if (items.some(i => i.kind === 'message' && i.details?.outcome)) kinds.push('outcome');
        return kinds;
    }

    /** The popup is built with `settings`, so it's bound after construction and before `start()`. */
    bind(popup: ChatPopup): void {
        this._popup = popup;
        const screen = () => {
            popup.showScreen(this.settings.confirmedComputerEnabled, this.settings.confirmedSeeWithoutAsking);
            if (!this.settings.hasUnsaved) popup.hideError('settings');
        };
        this._computerSignal = this.settings.connect('changed::computer', screen);
        this._saveFailedSignal = this.settings.connect('save-failed', (_s, message) => {
            screen();
            popup.showError(`Couldn’t save setting: ${message}`, { source: 'settings' });
        });
        screen();
    }

    start(): void {
        this._client.start();
    }

    destroy(): void {
        this._destroyed = true;
        this._navSeq++;
        this._voice.destroy();
        if (this._computerSignal) {
            this.settings.disconnect(this._computerSignal);
            this._computerSignal = 0;
        }
        if (this._saveFailedSignal) {
            this.settings.disconnect(this._saveFailedSignal);
            this._saveFailedSignal = 0;
        }
        this._client.destroy();
    }

    // ── Popup callbacks ─────────────────────────────────────────────────────

    send(text: string): void {
        this._popup.hideError();
        const unusable = this._providerProblem();
        if (unusable) {
            this._popup.showError(unusable);
            this._popup.restoreDraft(text);
            return;
        }
        if (this._status === 'unavailable' || this._status === 'incompatible') {
            this._popup.showError(`Mei's runtime isn't reachable. ${this._statusDetail}`, { source: 'connection' });
            this._popup.restoreDraft(text);
            return;
        }
        if (!this._popup.isExpanded) this._popup.close();
        const draftKey = this._current;
        this._drafts.clearText(draftKey);
        const attachment = this._drafts.getAttachment(draftKey);
        const nav = this._navSeq;
        this._client.call<SubmitReply>('SubmitInput', {
            command_id: GLib.uuid_string_random(),
            conversation_id: draftKey,
            text,
            ...(attachment ? { attachment } : {}),
        }).then(reply => {
            if (this._destroyed) return;
            this._drafts.clearAttachmentIfSame(draftKey, attachment);
            if (nav !== this._navSeq) {
                if (this._current === draftKey) this._voice.syncAttachment();
                return; // navigated away while SubmitInput was in flight
            }
            this._current = reply.conversation_id;
            this._voice.syncAttachment();
            this._render();
        }).catch((e: RuntimeError) => {
            if (this._destroyed) return;
            if (nav === this._navSeq) this._popup.restoreDraft(text);
            this._showFailure(e);
        });
    }

    voiceListen(): void {
        this._voice.listenShortcut();
    }

    /** The screen switch beside Live flips the setting itself, so Settings and the button agree (0039). */
    screenToggle(): void {
        this._popup.hideError('settings');
        const next = !this.settings.confirmedSeeWithoutAsking;
        if (this.settings.hasUnsaved && this.settings.seeWithoutAsking === next) {
            this._reloadSettings();
            return;
        }
        this.settings.setSeeWithoutAsking(next);
    }

    voiceToggle(): void {
        this._voice.toggle();
    }

    dictate(): void {
        this._voice.dictate();
    }

    readAloud(messageId: string, text: string): void {
        this._voice.readAloud(messageId, text);
    }

    voiceStop(): void {
        this._voice.stop();
    }

    /** "Ask about this" (§18.4): a new chat whose first message carries the window and selection. */
    askAbout(attachment: Attachment | null): void {
        if (this._popup.isShowingHistory) this._popup.hideHistoryList();
        this.newChat();
        this._drafts.setAttachment(this._current, attachment);
        this._voice.syncAttachment();
        this._popup.open();
    }

    /** Files or text dropped on Mei's button (0027): they go with the next message in this conversation. */
    attachDrop(drop: Drop): void {
        if (this._popup.isShowingHistory) this._popup.hideHistoryList();
        this._drafts.applyDrop(this._current, drop);
        this._voice.syncAttachment();
        this._popup.open();
    }

    removeAttachment(): void {
        this._drafts.setAttachment(this._current, null);
        this._voice.syncAttachment();
    }

    approve(approvalId: string, scope: ApprovalScope): void {
        this._resolve({ approval_id: approvalId, decision: 'allow', scope });
    }

    deny(approvalId: string): void {
        this._resolve({ approval_id: approvalId, decision: 'deny', scope: 'once' });
    }

    /** Decline, then say what to do instead: the words join the task, as a message would. */
    denyWith(approvalId: string, text: string): void {
        const nav = this._navSeq;
        const convId = this._current;
        this._resolve({ approval_id: approvalId, decision: 'deny', scope: 'once' }, () => {
            if (nav === this._navSeq && this._current === convId) this.send(text);
        });
    }

    answer(requestId: string, value: InputAnswer): void {
        this._popup.hideError();
        this._client.call('AnswerInput', { command_id: GLib.uuid_string_random(), request_id: requestId, value })
            .catch((e: RuntimeError) => {
                if (this._destroyed) return;
                this._popup.retryInteraction();
                this._showFailure(e);
            });
    }

    resume(taskId: string): Promise<boolean> {
        return this._work.resume(taskId);
    }

    pause(taskId: string): Promise<boolean> {
        return this._work.pause(taskId);
    }

    openWork(taskId: string): void {
        this._work.openWork(taskId);
    }

    findPicture(taskId: string, actionId: string): Promise<Picture | null> {
        return this._work.findPicture(taskId, actionId);
    }

    stopTask(taskId: string): void {
        this._work.stopTask(taskId);
    }

    /** From the popup, which only the Shell process can show: no "Mei will now remember" notification. */
    keepMemory(memoryId: string): Promise<boolean> {
        this._popup.hideError();
        return this._client.call('UpdateMemory', {
            command_id: GLib.uuid_string_random(),
            memory_id: memoryId,
            patch: { status: 'active' },
        })
            .then(() => !this._destroyed)
            .catch((e: RuntimeError) => {
                this._showFailure(e);
                return false;
            });
    }

    forgetMemory(memoryId: string): Promise<boolean> {
        this._popup.hideError();
        return this._client.call('ForgetMemory', { command_id: GLib.uuid_string_random(), memory_id: memoryId })
            .then(() => !this._destroyed)
            .catch((e: RuntimeError) => {
                this._showFailure(e);
                return false;
            });
    }

    private _resolve(args: { approval_id: string; decision: 'allow' | 'deny'; scope: ApprovalScope }, then?: () => void): void {
        this._popup.hideError();
        this._client.call('ResolveApproval', { command_id: GLib.uuid_string_random(), ...args })
            .then(() => { if (!this._destroyed) then?.(); })
            .catch((e: RuntimeError) => {
                if (this._destroyed) return;
                this._popup.retryInteraction();
                this._showFailure(e);
            });
    }

    cancel(): void {
        const task = this._current ? this._projection.activeTask(this._current) : null;
        if (!task) return;
        this._client.call('Cancel', { command_id: GLib.uuid_string_random(), task_id: task.id })
            .catch((e: RuntimeError) => this._showFailure(e));
    }

    private _resetTransientView(): void {
        this._draftTaskId = null;
        this._popup.showInteraction(null);
        this._popup.setLoading(false);
        this._popup.clearMessages();
        this._popup.hideError();
    }

    private _switchConversation(id: string | null): number {
        const prev = this._current;
        if (prev !== id) this._drafts.saveText(prev, this._popup.inputText);
        const nav = ++this._navSeq;
        this._current = id;
        if (prev !== id) {
            this._resetTransientView();
            this._popup.setDraft(this._drafts.getText(id));
        }
        this._voice.syncAttachment();
        return nav;
    }

    newChat(): void {
        this._drafts.clearNewChat();
        this._switchConversation(null);
        this._resetTransientView();
        this._popup.setDraft('');
        this.onStateChanged?.();
    }

    showHistoryList(): void {
        this._popup.showHistoryList(this._historyItems());
    }

    loadChat(id: string): void {
        const nav = this._switchConversation(id);
        // If already loaded in projection, render immediately so visible messages never lag behind `_current` (UX-101).
        if (this._projection.loaded.has(id)) this._render();
        void this._loadConversation(id, nav);
    }

    /** From a notification: show this conversation in the popup, in whichever mode it is in. */
    openConversation(id: string): void {
        this._popup.hideHistoryList();
        const nav = this._switchConversation(id);
        this._popup.open();
        if (this._projection.loaded.has(id)) this._render();
        void this._loadConversation(id, nav);
    }

    private _historyItems(): ChatSummary[] {
        return this._projection.summaries().map(s => ({ id: s.id, title: s.title, active: activeLabel(s.active) }));
    }

    deleteChat(id: string): void {
        this._client.call('DeleteConversation', { command_id: GLib.uuid_string_random(), conversation_id: id })
            .then(() => {
                this._drafts.deleteConversation(id);
                if (!this._destroyed && this._current === id) this.newChat();
            })
            .catch((e: RuntimeError) => this._showFailure(e));
    }

    reload(taskId: string): void {
        const interrupted = this._current ? this._projection.interruptedTask(this._current) : null;
        if (interrupted && interrupted.id === taskId) {
            this._popup.hideError();
            this._client.call('Resume', { command_id: GLib.uuid_string_random(), task_id: interrupted.id })
                .catch((e: RuntimeError) => this._showFailure(e));
            return;
        }
        this._popup.showError('Regenerating a reply isn’t available with the Mei runtime yet.');
    }

    toggleExpand(_isExpanded: boolean): void {
        this._render();
    }

    // ── Events and rendering ────────────────────────────────────────────────

    private _onEvent(event: Envelope): void {
        if (this._voice.handleEvent(event)) return;
        const result = this._projection.applyEvent(event);
        if (result === 'gap') {
            Logger.warn(Tag.Extension, `Missed runtime events before seq ${event.seq}; re-attaching`);
            this._client.reattach();
            return;
        }
        if (result !== 'applied') return;
        if (event.type === 'config.changed') {
            this._reloadSettings();
            return;
        }
        if (event.type === 'conversation.deleted') {
            this._drafts.deleteConversation(String(event.payload.conversation_id));
            if (event.payload.conversation_id === this._current) {
                this.newChat();
                if (this._popup.isShowingHistory) this._popup.refreshHistoryList(this._historyItems());
                return;
            }
        }
        const react = this._react(event);
        if (TASK_EVENTS.has(event.type) && this._popup.isShowingHistory) this._popup.refreshHistoryList(this._historyItems());
        if (this._current === null || event.conversation_id !== this._current) {
            if (TASK_EVENTS.has(event.type)) this.onStateChanged?.();
            return;
        }
        if (event.type === 'message.delta') {
            const stream = this._projection.streamFor(this._current);
            if (stream && this._popup.isExpanded) this._popup.showStreamingResponse(stream.text, stream.thinking);
            return;
        }
        // A spoken request's answer, or what it needs from the person, opens the popup (decision 0026).
        const voice = this._voice.answeringByVoice() && !this._popup.isOpen;
        if (event.type === 'task.finished') this._onTaskFinished(event, react === 'open' || voice);
        else if (ASKS.has(event.type)) this._onAsk(react === 'open' || voice);
        else if (event.type === 'message.completed' || AGENT_EVENTS.has(event.type)) this._render();
        else this._syncLoading();
        if (event.task_id && event.task_id === this._popup.workTaskId) this._work.refreshWork();
        this.onStateChanged?.();
    }

    private _react(event: Envelope): Reaction {
        if (!wantsPerson(event) || !event.conversation_id) return 'none';
        const id = event.conversation_id;
        const current = id === this._current;
        const task = current && event.task_id ? this._projection.loaded.get(id)?.tasks.get(event.task_id) : undefined;
        const react = reaction(event, {
            current,
            showing: current && this._popup.isOpen && !this._popup.isShowingHistory,
            elapsedMs: task ? Date.now() - task.created_at : null,
        });
        if (react === 'notify') {
            const notice = noticeFor(event, this._projection.conversations.get(id));
            if (notice) {
                this._lastNotice = notice;
                this.onNotice?.(notice);
            }
        }
        return react;
    }

    private _onAsk(open: boolean): void {
        this._render();
        if (open) this._popup.open();
    }

    private _onTaskFinished(event: EventEnvelope<'task.finished'>, open: boolean): void {
        const { state } = event.payload;
        this._render();
        if (state === 'INTERRUPTED') this._popup.showError('Mei restarted while answering. Regenerate the partial reply to continue.');
        if (open) this._popup.open();
    }

    private _render(): void {
        this.onStateChanged?.();
        if (!this._current) return;
        const conv = this._projection.loaded.get(this._current);
        if (!conv) return;
        const active = this._projection.activeTask(this._current);
        const all = this._timeline();
        const items = this._popup.isExpanded ? all : latestReply(all);
        this._popup.setLoading(false);
        this._popup.showTimeline(items, !active);
        this._popup.showInteraction(pendingInteraction(conv));
        if (!active || this._projection.waitingTask(this._current)) return;
        this._popup.setLoading(true);
        const stream = this._projection.streamFor(this._current);
        if (stream && (stream.text || stream.thinking)) this._popup.showStreamingResponse(stream.text, stream.thinking);
    }

    private _timeline(): TimelineItem[] {
        const conv = this._current ? this._projection.loaded.get(this._current) : undefined;
        if (!conv || !this._current) return [];
        const items = buildTimeline(conv).map(i => (i.kind === 'progress' ? this._work.withDebugPicture(i) : i));
        const interrupted = this._projection.interruptedTask(this._current);
        this._draftTaskId = null;
        if (interrupted?.draft) {
            this._draftTaskId = interrupted.id;
            items.push({
                kind: 'message', draft: true, message: {
                    id: `draft-${interrupted.id}`, conversation_id: this._current, task_id: interrupted.id,
                    role: 'assistant', content: `${interrupted.draft.text}\n\n*(interrupted: regenerate to continue)*`,
                    thinking: interrupted.draft.thinking || null, metadata: {}, created_at: interrupted.updated_at,
                },
            });
        }
        return items;
    }

    private _syncLoading(): void {
        if (!this._current) return;
        const active = this._projection.activeTask(this._current);
        this._popup.setLoading(active !== null && this._projection.waitingTask(this._current) === null);
    }

    private async _loadConversation(id: string, nav: number): Promise<void> {
        try {
            for (let attempt = 0; attempt < LOAD_ATTEMPTS; attempt++) {
                const reply = await this._client.call<ConversationReply>('GetConversation', { conversation_id: id });
                if (nav !== this._navSeq || this._current !== id) return;
                if (this._projection.applyConversation(reply)) {
                    if (nav === this._navSeq && this._current === id) this._render();
                    return;
                }
            }
            Logger.warn(Tag.Extension, `Gave up loading conversation ${id}: it changed during each of ${LOAD_ATTEMPTS} attempts`);
        } catch (e) {
            if (nav === this._navSeq && this._current === id) this._showFailure(e as RuntimeError);
        }
    }

    private _showFailure(error: RuntimeError): void {
        if (this._destroyed) return;
        const message = error.code === 'Busy' ? 'Mei is still answering. Stop it first, or wait.' : error.message;
        this._popup.setLoading(false);
        this._popup.showError(`${message}`);
        this._popup.open();
    }

    // ── Setup ───────────────────────────────────────────────────────────────

    private async _checkSetup(): Promise<void> {
        if (this._setupChecked || this._destroyed) return;
        try {
            const status = await this._client.call<SetupStatusReply>('SetupStatus');
            if (this._destroyed) return;
            this._setupChecked = true;
            if (!status.completed && !status.offered && this.onSetupNeeded) {
                this.setupOffered = true;
                this.onSetupNeeded();
            }
        } catch (e) {
            if (!this._destroyed) Logger.warn(Tag.Extension, `Checking setup failed: ${(e as Error).message}`);
        }
    }

    // ── Provider settings ───────────────────────────────────────────────────

    private _reloadSettings(): void {
        this.settings.reload().catch(e => Logger.warn(Tag.Extension, `Loading settings failed: ${(e as Error).message}`));
    }

    private _providerProblem(): string | null {
        if (!this.settings.loaded) return null;
        if (this.settings.active === 'fake') return null;
        const id = resolveProviderId(this.settings.active);
        if (!id) return 'Choose a model provider in Mei\'s settings first.';
        const profile = getProviderProfile(id);
        if (!profile.selectable) return `${profile.label} is no longer available. Choose another provider in Mei's settings.`;
        return this.settings.provider(id).model.trim() ? null : `Choose a ${profile.label} model in Mei's settings first.`;
    }
}
