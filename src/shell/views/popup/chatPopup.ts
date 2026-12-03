/**
 * The chat popup under the panel button. It owns the menu, the two views (chat and history), the
 * compact/expanded mode and the animations between them; the parts inside are their own modules:
 *
 *   ┌ PopupHeader ──────── Clear | New chat · History · Expand · Settings ┐
 *   │ MessageList ──────── the latest reply (compact) or the conversation  │
 *   │ InteractionPanel ─── what Mei waits for, in place of the composer    │
 *   │ Composer ─────────── message box + Ask/Stop · mic · voice            │
 *   │ ErrorPill ────────── a notice: Close, and Set up or Copy             │
 *   └───────────────────────────────────────────────────────────────────────┘
 *   HistoryPanel replaces all of it while the saved chats are listed, and LargePage while it shows
 *   what Mei is doing or an attachment (decision 0034).
 *
 * Settings aren't part of the popup: the gear opens Mei's Settings window.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';
import * as BoxPointer from 'resource:///org/gnome/shell/ui/boxpointer.js';
import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';

import { Logger, Tag } from '../../../client/glib/logger.js';
import { iconButton } from '../effects.js';
import type { ThemeManager } from '../theme.js';
import { AttachmentChip } from '../chat/attachmentChip.js';
import { voiceLine, type VoiceView } from '../../../domain/state/voice.js';
import { Composer } from '../chat/composer.js';
import type { BarState } from '../../../domain/state/voiceBarModel.js';
import { attachmentLabel, attachmentTitle, canOpen } from '../../../domain/state/attachment.js';
import type { Disposable, PopupDelegate } from '../../../domain/contracts/interfaces.js';
import type { Attachment, Picture } from '../../../domain/contracts/protocol.js';
import type { Interaction, TimelineItem, WorkView } from '../../../domain/state/timeline.js';
import type { CardActions } from '../chat/cards.js';
import { InteractionPanel } from '../chat/interaction.js';
import { MessageList } from '../chat/messageList.js';
import { listedItems } from '../chat/timelineView.js';
import { ErrorPill, type NoticeAction } from './errorPill.js';
import { PopupHeader } from './header.js';
import { HistoryPanel, type ChatSummary } from './historyPanel.js';
import { LargePage, type PageContent } from './largePage.js';
import { largePageSize } from '../../../domain/state/pageSize.js';
import { WorkPage } from './workPage.js';
import { SourceSet } from '../../../client/glib/sources.js';
import { loadPicture } from '../viewers/common.js';
import { fileViewer, textViewer, type PdfPages, type ViewerHost } from '../viewers/index.js';

export type { ChatSummary } from './historyPanel.js';

const COMPACT_WIDTH = 350;
const EXPANDED_WIDTH = 650;
const FOCUS_AFTER_OPEN_MS = 50;
const FADE_MS = 150;
const RESIZE_MS = 200;
/** The picture at the top of a task's steps, in CSS pixels. */
const THUMBNAIL = { width: 160, height: 100 };

export class ChatPopup implements Disposable {
    /** The runtime's PDF pages, for the PDF viewer; null: PDFs show as files. */
    pdf: PdfPages | null = null;

    private _delegate: PopupDelegate | null = null;
    private readonly _sources = new SourceSet();
    private readonly _menu: PopupMenu.PopupMenu;
    private readonly _item: PopupMenu.PopupBaseMenuItem;
    private readonly _container = new St.BoxLayout({ vertical: true, style_class: 'mei-container', width: COMPACT_WIDTH });
    private readonly _chatView = new St.BoxLayout({ vertical: true, x_expand: true, y_expand: true });
    private readonly _content = new St.BoxLayout({ vertical: true, x_expand: true, y_expand: true });
    private readonly _header: PopupHeader;
    private readonly _messages: MessageList;
    private readonly _composer: Composer;
    private readonly _error: ErrorPill;
    private readonly _attachment: AttachmentChip;
    private readonly _interaction: InteractionPanel;
    private readonly _history: HistoryPanel;
    private readonly _page: LargePage;
    private readonly _themeSignal: number;
    private _expanded = false;
    private _voiceReady = false;
    private _loading = false;
    private _showingHistory = false;
    private _showingPage = false;
    private _closingPage = false;
    /** What the chip shows, opened when it is clicked. */
    private _attached: Attachment | null = null;
    private _focusId = 0;
    private _transitionSeq = 0;
    private _destroyed = false;

    constructor(anchor: St.Widget, private readonly _theme: ThemeManager, extensionPath: string) {
        const screenHeight = Main.layoutManager.primaryMonitor?.height ?? 1080;
        const contentMaxHeight = Math.round(screenHeight * 0.60);

        this._menu = new PopupMenu.PopupMenu(anchor, 0.5, St.Side.TOP);
        this._menu.actor.add_style_class_name('mei-popup');
        this._menu.box.add_style_class_name('mei-menu-box');
        Main.uiGroup.add_child(this._menu.actor);
        // Escape on the large page goes back to the chat; anywhere else it closes the popup as before.
        // Connected before addMenu: the menu manager closes the menu on Escape from the same signal,
        // and the first handler to stop it wins.
        this._menu.actor.connect('captured-event', (_actor: Clutter.Actor, event: Clutter.Event) => {
            if (!this._showingPage || event.type() !== Clutter.EventType.KEY_PRESS
                || event.get_key_symbol() !== Clutter.KEY_Escape) return Clutter.EVENT_PROPAGATE;
            this.closePage();
            return Clutter.EVENT_STOP;
        });
        Main.panel.menuManager.addMenu(this._menu);
        this._menu.close();
        this._menu.connect('open-state-changed', (_menu: PopupMenu.PopupMenu, isOpen: boolean) => {
            this._onOpenStateChanged(isOpen);
            return undefined;
        });
        this._item = new PopupMenu.PopupBaseMenuItem({ reactive: false, can_focus: false });
        this._item.add_style_class_name('mei-popup-item');
        this._item.add_child(this._container);
        this._menu.addMenuItem(this._item);

        this._header = new PopupHeader({
            onClear: () => this._newChat(),
            onNewChat: () => this._newChat(),
            onHistory: () => this._delegate?.onHistoryRequested(),
            onToggleExpand: () => this.toggleExpand(),
            onSettings: () => {
                this._menu.close();
                this._delegate?.onOpenSettings();
            },
        });
        this._messages = new MessageList(this._sources, contentMaxHeight, {
            animateHeight: change => this._animateHeight(change),
            onReload: taskId => this._delegate?.onReload(taskId),
            canReadAloud: () => this._voiceReady,
            onReadAloud: (messageId, text) => this._delegate?.onReadAloud(messageId, text),
            onOpenAttachment: attachment => this.openAttachment(attachment),
        });
        this._composer = new Composer(this._sources, Math.round(screenHeight * 0.20), {
            onSend: text => this._delegate?.onSend(text),
            onStop: () => this._delegate?.onCancel(),
            onDictate: () => this._delegate?.onDictate(),
            onVoice: () => this._delegate?.onVoice(),
            onScreen: () => this._delegate?.onScreen(),
        }, Gio.FileIcon.new(Gio.File.new_for_path(`${extensionPath}/icons/mei-voice-symbolic.svg`)));
        this._error = new ErrorPill(this._sources);
        this._attachment = new AttachmentChip(() => this._delegate?.onRemoveAttachment(), () => {
            if (this._attached) this.openAttachment(this._attached);
        });
        this._interaction = new InteractionPanel(this._cards());
        this._history = new HistoryPanel(this._sources, contentMaxHeight, {
            onBack: () => this.hideHistoryList(),
            onLoadChat: id => this._delegate?.onLoadChat(id),
            onDeleteChat: id => this._delegate?.onDeleteChat(id),
        });
        this._page = new LargePage(() => this.closePage());

        for (const part of [this._messages.actor, this._attachment.actor, this._interaction.actor, this._composer.actor,
            this._error.actor])
            this._content.add_child(part);
        this._chatView.add_child(this._header.actor);
        this._chatView.add_child(this._content);
        this._container.add_child(this._chatView);
        this._container.add_child(this._history.actor);
        this._container.add_child(this._page.actor);

        this._applyTheme();
        this._themeSignal = this._theme.onThemeChanged(() => this._applyTheme());
    }

    // ── State ────────────────────────────────────────────────────────────────

    /** Bind the presenter delegate handling all user actions emitted by the popup. */
    bindDelegate(delegate: PopupDelegate): void {
        this._delegate = delegate;
    }

    get delegate(): PopupDelegate | null {
        return this._delegate;
    }

    openSettings(): void {
        this._delegate?.onOpenSettings();
    }

    get isExpanded(): boolean {
        return this._expanded;
    }

    get isOpen(): boolean {
        return this._menu.isOpen;
    }

    get isShowingHistory(): boolean {
        return this._showingHistory;
    }

    get isShowingPage(): boolean {
        return this._showingPage;
    }

    /** Root of the popup's content. Read by the dev-build test hooks only (shell/presenters/devHooks.ts). */
    get contentActor(): St.BoxLayout {
        return this._container;
    }

    open(): void {
        this._menu.open();
    }

    close(): void {
        this._menu.close();
    }

    toggle(): void {
        this._menu.toggle();
    }

    // ── Conversation ─────────────────────────────────────────────────────────

    /** The conversation (expanded) or its latest reply (compact), each reply with its details. */
    showTimeline(items: TimelineItem[], fadeLastAssistant = false): void {
        this._messages.showItems(listedItems(items, this._cards(), (taskId, actionId) => this._thumbnail(taskId, actionId)),
            fadeLastAssistant);
    }

    /** What Mei waits for takes the composer's place; nothing: the composer is back. */
    showInteraction(interaction: Interaction | null): void {
        const wasShowing = this._interaction.actor.visible;
        if (!interaction && !wasShowing) return;
        // Surface waiting approval/input cards over an open attachment viewer (UX-105).
        if (interaction && this._showingPage && !this._work()) this.closePage();
        this._animateHeight(() => {
            const shown = this._interaction.show(interaction);
            this._composer.actor.visible = !shown;
            if (!shown) this._keyboardBackToTheBox(); // the card had it, and is gone
        });
        // A new card while the popup is open gets the keyboard; one that arrived while it was closed gets
        // it when the popup opens (below), rather than the hidden message box.
        if (interaction && this._interaction.changed && this.isOpen) this._interaction.focus();
    }

    /** The answer didn't reach Mei: the interaction can be answered again. */
    retryInteraction(): void {
        this._interaction.retry();
    }

    private _cards(): CardActions {
        return {
            onApprove: (id, scope) => this._delegate?.onApprove(id, scope),
            onDeny: id => this._delegate?.onDeny(id),
            onDenyWith: (id, text) => this._delegate?.onDenyWith(id, text),
            onAnswer: (id, value) => this._delegate?.onAnswer(id, value),
            onResume: id => this._delegate?.onResume(id),
            onStopTask: id => this._delegate?.onStopTask(id),
            onKeepMemory: id => this._delegate?.onKeepMemory(id),
            onForgetMemory: id => this._delegate?.onForgetMemory(id),
        };
    }

    clearMessages(): void {
        this._animateHeight(() => {
            this._messages.clear();
            this._keyboardBackToTheBox(); // a new chat: type right away
        });
    }

    /** While the popup is open and nothing else holds the keyboard (what held it went away), the
     * message box takes it, so typing goes where the person expects. */
    private _keyboardBackToTheBox(): void {
        if (!this.isOpen || !this._composer.actor.visible) return;
        const focus = global.stage.get_key_focus();
        if (!focus || focus === global.stage || !focus.mapped || this._interaction.actor.contains(focus))
            this._composer.focus();
    }

    setLoading(loading: boolean): void {
        if (this._loading === loading) return;
        this._loading = loading;
        this._composer.setState(loading, this._expanded);
        this._messages.setLoading(loading);
    }

    showStreamingResponse(content: string, thinking: string): void {
        this._messages.showStreaming(content, thinking);
    }

    /** Voice in the composer: the mic and voice buttons, and while talking, what it's doing and heard. */
    showVoice(view: VoiceView): void {
        const talking = ['listening', 'thinking', 'speaking', 'paused'].includes(view.state) && !view.dictating;
        const dictating = view.dictating && ['listening', 'paused'].includes(view.state);
        const mode = dictating ? 'dictating' : talking ? 'talking' : 'idle';
        this._voiceReady = !['off', 'unavailable', 'starting'].includes(view.state);
        const bar = talking && ['listening', 'thinking', 'speaking'].includes(view.state) ? view.state as BarState : null;
        this._messages.setLive(talking);
        this._composer.setVoice({ available: view.state !== 'off', mode, status: voiceLine(view).status, bar,
            transcript: talking && view.state !== 'speaking' ? view.transcript : '' });
    }

    /** How loud the person or Mei is, for the Live bar. */
    voiceLevel(source: 'mic' | 'mei', levels: number[], stepMs: number): void {
        this._composer.voiceLevel(source, levels, stepMs);
    }

    /** The screen switch: shown once Mei may use the computer; `on`: it looks without asking. */
    showScreen(available: boolean, on: boolean): void {
        this._composer.setScreen(available, on);
    }

    /** The reply Read aloud is reading, or none: its button shows Stop. */
    setReading(messageId: string | null): void {
        this._messages.setReading(messageId);
    }

    /** The message box's sizes (for the dev hooks' tests). */
    get inputSizes(): Record<string, number> {
        return __DEV__ ? this._composer.debugSizes() : {};
    }

    /** What's in the message box now (for the dev hooks' tests). */
    get inputText(): string {
        return this._composer.entry.get_text();
    }

    /** A message that couldn't be sent goes back in the box, unless they've started another. */
    restoreDraft(text: string): void {
        this._composer.restoreDraft(text);
    }

    /** Replace the composer text when switching between conversations (UX-101). */
    setDraft(text: string): void {
        this._composer.setDraft(text);
    }

    /** Dictated words so far (`final`: an utterance done), into the message box. */
    dictate(text: string, final: boolean, raw = text): void {
        this._composer.dictate(text, final, raw);
    }

    /** Show what the next message will carry ("About: …"), or nothing. */
    showAttachment(attachment: Attachment | null): void {
        this._attached = attachment;
        this._animateHeight(() => this._attachment.show(attachment ? attachmentLabel(attachment) : null,
            attachment !== null && canOpen(attachment)));
    }

    /** A notice: closable; with an action when there's a way forward; `source` lets its cause clear it. */
    showError(message: string, options: { action?: NoticeAction; source?: string } = {}): void {
        this._error.show(message, options);
    }

    hideError(source?: string): void {
        if (source === undefined || this._error.source === source) this._error.hide();
    }

    // ── History list ─────────────────────────────────────────────────────────

    showHistoryList(items: ChatSummary[]): void {
        this._history.show(items);
        this._transitionTo(this._history.actor, () => {
            this._showingHistory = true;
        });
    }

    /** Redraw the history list in place, if it is showing (a task started or finished). */
    refreshHistoryList(items: ChatSummary[]): void {
        if (this._showingHistory) this._history.show(items);
    }

    hideHistoryList(): void {
        if (!this._showingHistory) return;
        this._transitionTo(this._chatView, () => {
            this._showingHistory = false;
            this._composer.queueLayout('cursor');
        }, this._width());
    }

    // ── Large page (decision 0034) ───────────────────────────────────────────

    /** An attachment on the large page: its first file (the others a step away), or its text. */
    openAttachment(attachment: Attachment, index = 0): void {
        if (!canOpen(attachment)) return;
        if (attachment.kind !== 'files') {
            this.showPage(textViewer(attachmentTitle(attachment), attachment.text, this._viewerHost()));
            return;
        }
        const paths = attachment.paths ?? [];
        const at = Math.max(0, Math.min(index, paths.length - 1));
        const prefix = paths.length > 1 ? () => this._stepper(attachment, at, paths.length) : undefined;
        const content = fileViewer(paths[at], this._viewerHost(prefix));
        if (prefix) content.actions.unshift(...prefix());
        this.showPage(content);
    }

    /** A file on the large page (the dev hooks' tests open each kind this way). */
    openFile(path: string): void {
        this.showPage(fileViewer(path, this._viewerHost()));
    }

    /** What Mei is doing in this task, on the large page; again while it shows: the newer state. */
    showWork(view: WorkView): void {
        const work = this._work();
        if (work && work.taskId === view.taskId) {
            work.update(view);
            return;
        }
        this.showPage(new WorkPage(view, this._pageBodySize(), {
            onPause: id => this._delegate?.onPauseTask(id),
            onGoOn: id => this._delegate?.onResume(id),
            onStop: id => this._delegate?.onStopWork(id),
        }));
    }

    showWorkPicture(picture: Picture): void {
        this._work()?.showPicture(picture);
    }

    /** The task the work page shows, if it is showing. */
    get workTaskId(): string | null {
        return this._work()?.taskId ?? null;
    }

    get workPicture(): string | null {
        return this._work()?.shownPicture ?? null;
    }

    /** The large page's state and size, and the popup's (for the dev hooks' tests). */
    get pageState(): Record<string, unknown> {
        if (!__DEV__) return {};
        const content = this._page.content as (PageContent & { mode?: string; debugState?: unknown }) | null;
        const [x, y] = this._page.actor.get_transformed_position();
        return {
            open: this._showingPage, title: this._page.content ? this._titleText() : '', mode: content?.mode ?? null,
            work: content instanceof WorkPage ? content.debugState : null,
            page: { x: Math.round(x), y: Math.round(y), width: this._page.actor.width, height: this._page.actor.height },
            popup: { width: this._container.width, height: this._container.height },
            expected: this._page.size,
        };
    }

    /** Show `content` on the large page, growing into it; already there: in place. */
    showPage(content: PageContent): void {
        this._page.show(content);
        if (this._showingPage && !this._closingPage) return;
        this._closingPage = false;
        this._page.setSize(this._pageSize());
        this._transitionTo(this._page.actor, () => {
            this._showingPage = true;
            this._showingHistory = false; // opened over History (a test hook): Back goes to the chat
            this._page.focus();
        }, this._page.size.width, () => this._placeUnderTopBar(true));
    }

    /** Back to the chat, as History goes back: fade, resize, fade in. */
    closePage(): void {
        if (!this._showingPage || this._closingPage) return;
        this._closingPage = true;
        this._transitionTo(this._chatView, () => {
            this._showingPage = false;
            this._closingPage = false;
            this._page.clear();
            this._composer.queueLayout('cursor');
            this._composer.focus();
        }, this._width(), () => this._placeUnderTopBar(false));
    }

    /** The page hangs centred under the whole top bar; the chat under Mei's button, as the menu opens it. */
    private _placeUnderTopBar(centred: boolean): void {
        this._menu._boxPointer.setPosition(centred ? Main.panel : this._menu.sourceActor, 0.5);
    }

    /** The work page, from the moment it is shown (its picture loads while the page grows) until it closes. */
    private _work(): WorkPage | null {
        const content = this._page.content;
        return !this._closingPage && content instanceof WorkPage ? content : null;
    }

    private _titleText(): string {
        const walk = (actor: Clutter.Actor): string => {
            if (actor instanceof St.Label && actor.has_style_class_name('mei-page-title')) return actor.text;
            for (const child of actor.get_children()) {
                const found = walk(child);
                if (found) return found;
            }
            return '';
        };
        return walk(this._page.actor);
    }

    private _pageSize() {
        const index = Main.layoutManager.primaryIndex;
        const monitor = Main.layoutManager.primaryMonitor ?? { width: 1920, height: 1080 };
        const area = Main.layoutManager.getWorkAreaForMonitor(index);
        return largePageSize(monitor, area);
    }

    private _pageBodySize() {
        if (!this._showingPage) this._page.setSize(this._pageSize());
        return this._page.bodySize;
    }

    private _viewerHost(prefixActions?: () => St.Widget[]): ViewerHost {
        const page = this._page;
        if (!this._showingPage) page.setSize(this._pageSize());
        return {
            bodySize: page.bodySize,
            pdf: this.pdf,
            setTitle: title => page.setTitle(title),
            replace: content => {
                if (prefixActions) content.actions.unshift(...prefixActions());
                page.show(content);
            },
            onLeft: () => this._menu.close(),
        };
    }

    /** Previous and next, for an attachment of several files. */
    private _stepper(attachment: Attachment, at: number, count: number): St.Widget[] {
        const step = (icon: string, name: string, to: number) => {
            const button = iconButton(icon, name);
            button.reactive = to >= 0 && to < count;
            button.connect('clicked', () => this.openAttachment(attachment, to));
            return button;
        };
        const where = new St.Label({ text: `${at + 1} of ${count}`, style_class: 'mei-card-muted', y_align: Clutter.ActorAlign.CENTER });
        return [step('go-previous-symbolic', 'Previous file', at - 1), where, step('go-next-symbolic', 'Next file', at + 1)];
    }

    /** The latest picture of the screen, small, at the top of a task's steps; a click opens the work page. */
    private _thumbnail(taskId: string, actionId: string): St.Widget {
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        const size = { width: THUMBNAIL.width * scale, height: THUMBNAIL.height * scale };
        const button = new St.Button({ style_class: 'mei-work-thumbnail', can_focus: true, reactive: true, track_hover: true,
            accessible_name: 'See what Mei is doing', x_align: Clutter.ActorAlign.START });
        button.set_size(size.width, size.height);
        button.connect('clicked', () => this._delegate?.onOpenWork(taskId));
        // The list may be redrawn (and this button destroyed) before the lookup answers.
        let gone = false;
        button.connect('destroy', () => {
            gone = true;
        });
        this._delegate?.findPicture(taskId, actionId).then(picture => {
            if (picture && !gone) button.set_child(loadPicture(picture.path, size, picture));
        }).catch((e: Error) => Logger.debug(Tag.UI, `No thumbnail: ${e.message}`));
        return button;
    }

    // ── Compact / expanded ───────────────────────────────────────────────────

    /** Fade the content out, resize, let the controller re-render for the new mode, fade back in. */
    toggleExpand(): void {
        const seq = this._cancelTransitions();
        const fromWidth = Math.max(1, this._container.get_width() || this._width());
        const fromHeight = Math.max(1, this._container.get_height() || this._heightFor(this._activeView(), fromWidth));
        this._expanded = !this._expanded;
        if (this._expanded) this._container.add_style_class_name('expanded');
        else this._container.remove_style_class_name('expanded');
        this._composer.setState(this._loading, this._expanded);
        this._messages.setExpanded(this._expanded);
        this._header.showModeButtons(this._expanded);
        if (this._showingPage) {
            // The page has no mode of its own: changing modes goes back to the chat at once.
            this._showingPage = false;
            this._closingPage = false;
            this._placeUnderTopBar(false);
            this._page.actor.visible = false;
            this._page.clear();
            this._chatView.visible = true;
            this._chatView.opacity = 255;
        }
        if (!this._expanded && this._showingHistory) {
            // History is an expanded-mode view: leaving expanded mode goes straight back to chat.
            this._chatView.visible = true;
            this._chatView.opacity = 255;
            this._history.actor.visible = false;
            this._showingHistory = false;
        }
        const active = this._activeView();
        active.visible = true;
        active.opacity = 255;
        this._content.ease({
            opacity: 0,
            duration: FADE_MS,
            mode: Clutter.AnimationMode.EASE_OUT_QUAD,
            onComplete: () => {
                if (this._destroyed || seq !== this._transitionSeq) return;
                this._header.showExpandState(this._expanded);
                this._delegate?.onToggleExpand(this._expanded); // the controller re-renders for the new mode
                this._container.set_width(fromWidth);
                this._container.set_height(fromHeight);
                this._sources.idle(() => {
                    if (this._destroyed || seq !== this._transitionSeq) return GLib.SOURCE_REMOVE;
                    this._resize(this._activeView(), this._width(), () => {
                        this._composer.queueLayout('cursor');
                        this._content.ease({ opacity: 255, duration: FADE_MS, mode: Clutter.AnimationMode.EASE_IN_QUAD });
                    }, seq);
                    return GLib.SOURCE_REMOVE;
                }, GLib.PRIORITY_DEFAULT);
            },
        });
    }

    // ── Layout and animation ─────────────────────────────────────────────────

    private _cancelTransitions(): number {
        const seq = ++this._transitionSeq;
        for (const actor of [this._container, this._content, this._chatView, this._history.actor, this._page.actor])
            actor.remove_all_transitions();
        return seq;
    }

    private _width(): number {
        return this._expanded ? EXPANDED_WIDTH : COMPACT_WIDTH;
    }

    private _activeView(): St.BoxLayout {
        if (this._showingPage) return this._page.actor;
        return this._showingHistory ? this._history.actor : this._chatView;
    }

    private _heightFor(view: St.BoxLayout, width: number): number {
        const [, natural] = view.get_preferred_height(width);
        return Math.max(1, Math.ceil(natural));
    }

    /** Animate the container to `view`'s size at `width`, then let it size itself again. */
    private _resize(view: St.BoxLayout, width: number, onComplete: () => void, seq = this._transitionSeq): void {
        this._container.ease({
            width,
            height: this._heightFor(view, width),
            duration: RESIZE_MS,
            mode: Clutter.AnimationMode.EASE_OUT_QUAD,
            onComplete: () => {
                if (this._destroyed || seq !== this._transitionSeq) return;
                this._container.set_height(-1);
                onComplete();
            },
        });
    }

    /** Run `change`, then ease the popup's height to fit the result. */
    private _animateHeight(change: () => void): void {
        if (this._destroyed) return;
        const seq = this._transitionSeq;
        const width = Math.max(1, this._container.get_width() || COMPACT_WIDTH);
        const current = this._container.get_height();
        this._container.set_height(Math.max(1, current > 0 ? current : this._heightFor(this._activeView(), width)));
        change();
        this._sources.idle(() => {
            if (this._destroyed || seq !== this._transitionSeq) return GLib.SOURCE_REMOVE;
            this._resize(this._activeView(), width, () => {
                if (!this._showingHistory && !this._showingPage) this._composer.queueLayout('cursor');
            }, seq);
            return GLib.SOURCE_REMOVE;
        }, GLib.PRIORITY_DEFAULT);
    }

    /** Fade out the current view, resize to `target`, fade it in. `onSwap`: once the old view is gone. */
    private _transitionTo(target: St.BoxLayout, onComplete: () => void, width = this._container.get_width() || COMPACT_WIDTH,
        onSwap?: () => void): void {
        const seq = this._cancelTransitions();
        this._content.opacity = 255;
        const current = this._activeView();
        const pinSize = (view: St.BoxLayout) => {
            this._container.set_width(Math.max(1, this._container.get_width() || width));
            this._container.set_height(Math.max(1, this._container.get_height() || this._heightFor(view, width)));
        };
        if (current === target) {
            target.visible = true;
            target.opacity = 255;
            pinSize(target);
            onSwap?.();
            this._resize(target, width, onComplete, seq);
            return;
        }
        current.ease({
            opacity: 0,
            duration: FADE_MS,
            mode: Clutter.AnimationMode.EASE_OUT_QUAD,
            onComplete: () => {
                if (this._destroyed || seq !== this._transitionSeq) return;
                pinSize(current);
                current.visible = false;
                target.visible = true;
                target.opacity = 0;
                onSwap?.();
                this._resize(target, width, () => {
                    target.ease({ opacity: 255, duration: FADE_MS, mode: Clutter.AnimationMode.EASE_IN_QUAD });
                    onComplete();
                }, seq);
            },
        });
    }

    // ── Events and theme ─────────────────────────────────────────────────────

    private _onOpenStateChanged(isOpen: boolean): void {
        if (this._destroyed) return;
        Logger.debug(Tag.UI, `Popup ${isOpen ? 'opened' : 'closed'}`);
        this._focusId = this._sources.remove(this._focusId);
        if (isOpen) {
            if (this._showingPage) this._placeUnderTopBar(true); // opening put it back under the button
            // Focus after the open animation has given the entry its allocation.
            this._focusId = this._sources.timeout(FOCUS_AFTER_OPEN_MS, () => {
                this._focusId = 0;
                if (this._showingPage) this._page.focus();
                else if (this._showingHistory) return GLib.SOURCE_REMOVE;
                else if (this._interaction.actor.visible) this._interaction.focus();
                else this._composer.focus();
                return GLib.SOURCE_REMOVE;
            });
        } else {
            this._composer.stopBlink();
        }
        this._delegate?.onOpenStateChanged(isOpen);
    }

    private _newChat(): void {
        if (this._messages.hasMessages) this._delegate?.onNewChat();
    }

    private _applyTheme(): void {
        this._theme.applyTheme({
            menuBox: this._menu.box,
            popupItem: this._item,
            container: this._container,
        });
    }

    destroy(): void {
        if (this._destroyed) return;
        this._messages.destroy();
        this._destroyed = true;
        this._theme.disconnect(this._themeSignal);
        this._sources.destroy();
        for (const actor of [this._container, this._content, this._chatView, this._history.actor, this._page.actor])
            actor.remove_all_transitions();
        this._page.clear();
        this._composer.stopBlink();
        // Close first: removing a menu that is still open leaves the panel's menu manager holding
        // it, and the next popup to open touches the destroyed BoxPointer.
        if (this._menu.isOpen) this._menu.close(BoxPointer.PopupAnimation.NONE);
        Main.panel.menuManager.removeMenu(this._menu);
        Main.uiGroup.remove_child(this._menu.actor);
        this._menu.destroy();
    }
}
