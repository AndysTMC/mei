/**
 * Settings → Memory (§17): whether Mei remembers, what waits for review, and everything it
 * remembers, each one searchable, pinnable, local-only, or deletable; and "Forget everything".
 *
 * Keeping a memory from here announces it with a notification ("Mei will now remember"): the
 * runtime can't tell Settings from another program, and a memory goes into every future prompt.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';
import Gtk from 'gi://Gtk';

import type { MemoryView } from '../../domain/contracts/protocol.js';
import type { RuntimeSettings } from '../../client/dbus/settings.js';
import { memorySubtitle } from '../../domain/state/setupText.js';
import { buildMemoryRows, type Row } from '../rows.js';
import { SettingsSubpage } from '../base.js';

const MEMORY_PAGE_SIZE = 200;

export class MemoryPage extends SettingsSubpage {
    readonly page: Adw.NavigationPage;
    private readonly _review = new Adw.PreferencesGroup({
        title: 'To review',
        description: 'Mei found these in something it read, or worked them out while automatic saving was off. '
            + 'Nothing here is used until you keep it.',
    });
    private readonly _remembered = new Adw.PreferencesGroup({ title: 'Remembered' });
    private readonly _search = new Gtk.SearchEntry({ placeholder_text: 'Search', valign: Gtk.Align.CENTER });
    private readonly _toggles: Row<Adw.SwitchRow>[];
    private _rows: [Adw.PreferencesGroup, Gtk.Widget][] = [];
    private _pendingItems: MemoryView[] = [];
    private _pendingTotal = 0;
    private _pendingAll = 0;
    private _activeItems: MemoryView[] = [];
    private _activeTotal = 0;
    private _lastQuery = '';
    private _loading = 0;
    private readonly _loadingMore = new Set<'pending_review' | 'active'>();
    private _destroyed = false;

    constructor(private readonly _window: Adw.PreferencesWindow, private readonly _settings: RuntimeSettings) {
        super();
        const prefs = new Adw.PreferencesPage();
        const toggles = new Adw.PreferencesGroup();
        this._toggles = buildMemoryRows(_settings);
        for (const t of this._toggles) toggles.add(t.row);
        prefs.add(toggles);
        prefs.add(this._review);
        this._remembered.set_header_suffix(this._search);
        prefs.add(this._remembered);

        const danger = new Adw.PreferencesGroup();
        const forgetAll = new Adw.ButtonRow({ title: 'Forget everything', css_classes: ['destructive-action'] });
        forgetAll.connect('activated', () => this._confirmForgetAll());
        danger.add(forgetAll);
        prefs.add(danger);

        this._search.connect('search-changed', () => void this._load());
        const view = new Adw.ToolbarView({ content: prefs });
        view.add_top_bar(new Adw.HeaderBar());
        this.page = new Adw.NavigationPage({ title: 'Memory', child: view, tag: 'memory' });
        this.page.connect('shown', () => void this._load());
    }

    destroy(): void {
        this._destroyed = true;
        for (const t of this._toggles) t.destroy();
    }

    private async _load(): Promise<void> {
        if (this._destroyed) return;
        const loading = ++this._loading; // a newer search wins over a slower older one
        const query = this._search.get_text().trim();
        this._lastQuery = query;
        try {
            const [pending, listed] = await Promise.all([
                this._settings.memories(query, 'pending_review', { limit: MEMORY_PAGE_SIZE, offset: 0 }),
                this._settings.memories(query, 'active', { limit: MEMORY_PAGE_SIZE, offset: 0 }),
            ]);
            if (this._destroyed || loading !== this._loading) return;
            this._pendingItems = pending.memories;
            this._pendingTotal = pending.total ?? pending.memories.length;
            this._pendingAll = pending.pending;
            this._activeItems = listed.memories;
            this._activeTotal = listed.total ?? listed.memories.length;
            this._show(query);
        } catch (e) {
            if (this._destroyed || loading !== this._loading) return;
            this._clear();
            this._add(this._remembered, new Adw.ActionRow({ title: `Couldn’t load them: ${errorText(e)}` }));
        }
    }

    private async _loadMore(status: 'pending_review' | 'active', button?: Adw.ButtonRow): Promise<void> {
        if (this._destroyed || this._loadingMore.has(status)) return;
        this._loadingMore.add(status);
        button?.set_sensitive(false);
        const loading = this._loading;
        const query = this._lastQuery;
        const offset = status === 'pending_review' ? this._pendingItems.length : this._activeItems.length;
        try {
            const reply = await this._settings.memories(query, status, { limit: MEMORY_PAGE_SIZE, offset });
            if (this._destroyed || loading !== this._loading) return;
            if (status === 'pending_review') {
                const seen = new Set(this._pendingItems.map(m => m.id));
                this._pendingItems = [...this._pendingItems, ...reply.memories.filter(m => !seen.has(m.id))];
                this._pendingTotal = reply.total ?? this._pendingItems.length;
                this._pendingAll = reply.pending;
            } else {
                const seen = new Set(this._activeItems.map(m => m.id));
                this._activeItems = [...this._activeItems, ...reply.memories.filter(m => !seen.has(m.id))];
                this._activeTotal = reply.total ?? this._activeItems.length;
            }
            this._show(query);
        } catch (e) {
            if (!this._destroyed) {
                button?.set_sensitive(true);
                this._window.add_toast(new Adw.Toast({ title: `Couldn’t load more: ${errorText(e)}` }));
            }
        } finally {
            this._loadingMore.delete(status);
        }
    }

    private _show(query: string): void {
        this._clear();
        const showReview = this._pendingItems.length > 0 || (!query && this._pendingAll > 0);
        this._review.set_visible(showReview);
        this._review.set_title(this._pendingAll > this._pendingItems.length && !query
            ? `To review (${this._pendingAll})`
            : 'To review');
        for (const memory of this._pendingItems) this._add(this._review, this._pendingRow(memory));
        if (this._pendingItems.length < this._pendingTotal) {
            const more = new Adw.ButtonRow({
                title: `Show more (${this._pendingItems.length} of ${this._pendingTotal})`,
            });
            more.connect('activated', () => void this._loadMore('pending_review', more));
            this._add(this._review, more);
        }
        this._remembered.set_title(this._activeTotal > this._activeItems.length
            ? `Remembered (${this._activeTotal})`
            : 'Remembered');
        if (!this._activeItems.length) {
            this._add(this._remembered, new Adw.ActionRow({
                title: query ? 'Nothing matches.' : 'Nothing yet. Tell Mei “remember that…”, or let it learn as you work.',
            }));
        }
        for (const memory of this._activeItems) this._add(this._remembered, this._activeRow(memory));
        if (this._activeItems.length < this._activeTotal) {
            const more = new Adw.ButtonRow({
                title: `Show more (${this._activeItems.length} of ${this._activeTotal})`,
            });
            more.connect('activated', () => void this._loadMore('active', more));
            this._add(this._remembered, more);
        }
    }

    private _pendingRow(memory: MemoryView): Adw.ActionRow {
        const row = new Adw.ActionRow({ title: memory.text, subtitle: memorySubtitle(memory), title_lines: 3, use_markup: false });
        const keep = new Gtk.Button({ label: 'Keep', valign: Gtk.Align.CENTER, css_classes: ['suggested-action'] });
        const discard = new Gtk.Button({ label: 'Discard', valign: Gtk.Align.CENTER });
        keep.connect('clicked', () => this._act([keep, discard], () => this._settings.updateMemory(memory.id, { status: 'active' })));
        discard.connect('clicked', () => this._act([keep, discard], () => this._settings.forgetMemory(memory.id)));
        row.add_suffix(keep);
        row.add_suffix(discard);
        return row;
    }

    private _activeRow(memory: MemoryView): Adw.ActionRow {
        const row = new Adw.ActionRow({ title: memory.text, subtitle: memorySubtitle(memory), title_lines: 3, use_markup: false });
        const pin = new Gtk.ToggleButton({
            icon_name: 'view-pin-symbolic', active: memory.pinned, valign: Gtk.Align.CENTER, css_classes: ['flat'],
            tooltip_text: 'Pinned: used in every task, not only when it seems relevant',
        });
        const local = new Gtk.ToggleButton({
            icon_name: 'computer-symbolic', active: memory.sensitivity === 'local_only', valign: Gtk.Align.CENTER,
            css_classes: ['flat'], tooltip_text: 'Local only: never sent to a cloud model',
        });
        const remove = new Gtk.Button({
            icon_name: 'user-trash-symbolic', valign: Gtk.Align.CENTER, css_classes: ['flat'], tooltip_text: 'Forget this',
        });
        pin.connect('toggled', () => this._act([pin], () => this._settings.updateMemory(memory.id, { pinned: pin.get_active() })));
        local.connect('toggled', () => this._act([local], () => this._settings.updateMemory(memory.id,
            { sensitivity: local.get_active() ? 'local_only' : 'normal' })));
        remove.connect('clicked', () => this._act([pin, local, remove], () => this._settings.forgetMemory(memory.id)));
        for (const w of [pin, local, remove]) row.add_suffix(w);
        return row;
    }

    /** Run a change with its controls disabled, then show the list as the runtime has it now. */
    private _act(controls: Gtk.Widget[], change: () => Promise<void>): void {
        for (const c of controls) c.set_sensitive(false);
        change()
            .catch(e => {
                if (!this._destroyed) this._window.add_toast(new Adw.Toast({ title: `Couldn’t change it: ${errorText(e)}` }));
            })
            .finally(() => {
                if (!this._destroyed) void this._load();
            });
    }

    private _confirmForgetAll(): void {
        const dialog = new Adw.AlertDialog({
            heading: 'Forget everything?',
            body: 'Mei deletes every memory, including those waiting for review. This can’t be undone.',
        });
        dialog.add_response('cancel', 'Cancel');
        dialog.add_response('forget', 'Forget everything');
        dialog.set_response_appearance('forget', Adw.ResponseAppearance.DESTRUCTIVE);
        dialog.set_default_response('cancel');
        dialog.set_close_response('cancel');
        dialog.connect('response', (_d: Adw.AlertDialog, response: string) => {
            if (response !== 'forget') return;
            this._settings.forgetEverything()
                .then(n => {
                    if (!this._destroyed) this._window.add_toast(new Adw.Toast({ title: `Forgot ${n} ${n === 1 ? 'memory' : 'memories'}` }));
                })
                .catch(e => {
                    if (!this._destroyed) this._window.add_toast(new Adw.Toast({ title: `Couldn’t forget them: ${errorText(e)}` }));
                })
                .finally(() => {
                    if (!this._destroyed) void this._load();
                });
        });
        dialog.present(this._window);
    }

    private _clear(): void {
        for (const [group, row] of this._rows) group.remove(row);
        this._rows = [];
    }

    private _add(group: Adw.PreferencesGroup, row: Gtk.Widget): void {
        group.add(row);
        this._rows.push([group, row]);
    }
}

function errorText(e: unknown): string {
    return e instanceof Error ? e.message : String(e);
}
