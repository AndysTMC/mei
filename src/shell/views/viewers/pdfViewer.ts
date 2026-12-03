/**
 * PDFs, page by page. The Shell has no Poppler, so the runtime draws each page to a PNG with
 * pdftoppm inside its file sandbox (decision 0034), as the person scrolls to it: the pages in view
 * and one either side, two at a time. Without pdftoppm the file shows as "anything else".
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import St from 'gi://St';

import { Logger, Tag } from '../../../client/glib/logger.js';
import type { PageContent } from '../popup/largePage.js';
import type { Size } from '../../../domain/state/pageSize.js';
import { baseName, centeredNote, fileActions, loadPicture, scrolling, type PdfPages, type ViewerHost } from './common.js';
import { fileInfoContent } from './fileInfo.js';

/** Drawn this wide at most, so a page stays readable without being a screen tall per line. */
const MAX_PAGE_WIDTH = 900;
/** Until the first page says otherwise: A4's height for its width. */
const GUESSED_ASPECT = 1.414;
const AT_ONCE = 2;
/** Matches `.mei-viewer-pages` CSS spacing so virtualized spacers keep exact scroll geometry. */
const PAGE_GAP = 12;
/** Pages mounted above and below the viewport; keeps St actor count O(1) even for 10,000-page PDFs. */
const WINDOW_OVERSCAN = 2;

interface PageSlot {
    /** waiting: not yet asked; drawing: asked of the runtime; shown: rendered (or failed with message). */
    state: 'waiting' | 'drawing' | 'shown';
    width: number;
    height: number;
    path?: string;
    error?: string;
}

export class PdfContent implements PageContent {
    readonly actor = new St.Bin({ x_expand: true, y_expand: true, x_align: Clutter.ActorAlign.FILL, y_align: Clutter.ActorAlign.FILL });
    readonly actions: St.Widget[];
    readonly title: string;
    private readonly _container = new St.BoxLayout({ vertical: true, x_expand: true });
    private readonly _topSpacer = new St.Widget({ x_expand: true });
    private readonly _pages = new St.BoxLayout({ vertical: true, x_expand: true, style_class: 'mei-viewer-pages' });
    private readonly _bottomSpacer = new St.Widget({ x_expand: true });
    private readonly _scroll: St.ScrollView;
    private readonly _width: number;
    private readonly _gap: number;
    private _slots: PageSlot[] = [];
    private readonly _mounted = new Map<number, St.Bin>();
    private _windowStart = 0;
    private _windowEnd = -1;
    private _aspect = GUESSED_ASPECT;
    private _drawing = 0;
    private _destroyed = false;

    constructor(private readonly _path: string, private readonly _host: ViewerHost, private readonly _pdf: PdfPages) {
        this.title = baseName(_path);
        this.actions = fileActions(_path, _host);
        const scale = St.ThemeContext.get_for_stage(global.stage).scale_factor;
        this._width = Math.max(100, Math.min(_host.bodySize.width - 32, MAX_PAGE_WIDTH * scale));
        this._gap = Math.round(PAGE_GAP * scale);
        this._container.add_child(this._topSpacer);
        this._container.add_child(this._pages);
        this._container.add_child(this._bottomSpacer);
        this._scroll = scrolling(this._container);
        const adj = this._scroll.get_vadjustment();
        adj.connect('notify::value', () => this._syncVisible());
        adj.connect('notify::upper', () => this._syncVisible());
        adj.connect('notify::page-size', () => this._syncVisible());
        this.actor.set_child(centeredNote('Opening…'));
        _pdf.info(_path).then(({ pages }) => {
            if (this._destroyed) return;
            this._host.setTitle(`${this.title} · ${pages === 1 ? '1 page' : `${pages} pages`}`);
            const defaultHeight = Math.round(this._width * this._aspect);
            this._slots = Array.from({ length: pages }, () => ({ state: 'waiting', width: this._width, height: defaultHeight }));
            this.actor.set_child(this._scroll);
            this._syncVisible();
        }).catch((e: Error) => {
            if (this._destroyed) return;
            Logger.info(Tag.UI, `PDF shown as a file: ${e.message}`);
            this._host.replace(fileInfoContent(_path, _host, 'Mei can’t show this PDF’s pages here.'));
        });
    }

    /** Pages drawn so far, and how many there are (for the dev hooks' tests). */
    get mode(): string {
        return `pdf ${this._slots.filter(s => s.state === 'shown').length}/${this._slots.length}`;
    }

    /** Mount only the pages around the viewport and request drawing for visible unrendered pages. */
    private _syncVisible(): void {
        if (this._destroyed || !this._slots.length) return;
        const adj = this._scroll.get_vadjustment();
        const viewTop = Math.max(0, adj.value);
        const viewBottom = viewTop + Math.max(adj.page_size, this._width * this._aspect);

        // Locate visible page range in O(pages) numeric arithmetic without touching actors.
        let y = 0;
        let first = this._slots.length - 1;
        let last = 0;
        for (let i = 0; i < this._slots.length; i++) {
            const top = y;
            const bottom = top + this._slots[i].height;
            if (bottom >= viewTop && first === this._slots.length - 1) first = i;
            if (top <= viewBottom) last = i;
            y = bottom + this._gap;
        }
        const winStart = Math.max(0, first - WINDOW_OVERSCAN);
        const winEnd = Math.min(this._slots.length - 1, last + WINDOW_OVERSCAN);
        this._mountWindow(winStart, winEnd);

        const drawFirst = Math.max(0, first - 1);
        const drawLast = Math.min(this._slots.length - 1, last + 1);
        for (let i = drawFirst; i <= drawLast && this._drawing < AT_ONCE; i++) {
            if (this._slots[i].state === 'waiting') this._draw(i);
        }
    }

    private _mountWindow(start: number, end: number): void {
        if (start === this._windowStart && end === this._windowEnd && this._mounted.size > 0) return;
        for (const [idx, bin] of [...this._mounted.entries()]) {
            if (idx < start || idx > end) {
                bin.destroy();
                this._mounted.delete(idx);
            }
        }
        // Insert only newly entering pages at their exact window offset without re-parenting existing actors.
        for (let i = start; i <= end; i++) {
            if (!this._mounted.has(i)) {
                const bin = this._createBin(i);
                this._mounted.set(i, bin);
                this._pages.insert_child_at_index(bin, i - start);
            }
        }
        this._windowStart = start;
        this._windowEnd = end;
        this._updateSpacers();
    }

    private _createBin(index: number): St.Bin {
        const slot = this._slots[index];
        const bin = new St.Bin({ style_class: 'mei-viewer-page', x_align: Clutter.ActorAlign.CENTER });
        bin.set_size(Math.round(slot.width), Math.round(slot.height));
        this._populateBin(bin, index);
        return bin;
    }

    private _populateBin(bin: St.Bin, index: number): void {
        const slot = this._slots[index];
        if (slot.path) {
            const path = slot.path;
            const size: Size = { width: slot.width, height: slot.height };
            // Verify asynchronously that the runtime's temp PNG wasn't evicted; if gone, re-render (UX-106).
            Gio.File.new_for_path(path).query_info_async('standard::type', Gio.FileQueryInfoFlags.NONE,
                GLib.PRIORITY_DEFAULT, null, (file, res) => {
                    if (this._destroyed || this._mounted.get(index) !== bin) return;
                    try {
                        file!.query_info_finish(res);
                        bin.set_child(loadPicture(path, size, size));
                    } catch {
                        if (slot.path === path && slot.state === 'shown') {
                            slot.path = undefined;
                            slot.error = undefined;
                            slot.state = 'waiting';
                            this._syncVisible();
                        }
                    }
                });
        } else if (slot.error) {
            bin.set_child(centeredNote(`Page ${index + 1} couldn’t be shown: ${slot.error}`));
        }
    }

    private _updateSpacers(): void {
        let topH = 0;
        for (let i = 0; i < this._windowStart; i++) topH += this._slots[i].height + this._gap;
        let bottomH = 0;
        for (let i = this._windowEnd + 1; i < this._slots.length; i++) bottomH += this._slots[i].height + this._gap;
        this._topSpacer.set_height(Math.round(topH));
        this._bottomSpacer.set_height(Math.round(bottomH));
    }

    private _draw(index: number): void {
        const slot = this._slots[index];
        slot.state = 'drawing';
        this._drawing++;
        this._pdf.page(this._path, index + 1, Math.round(this._width)).then(({ path, width, height }) => {
            if (this._destroyed) return;
            const size = width > 0 && height > 0 ? { width, height } : { width: this._width, height: this._width * this._aspect };
            slot.path = path;
            slot.width = Math.round(size.width);
            slot.height = Math.round(size.height);
            slot.state = 'shown';
            this._fit(index, size);
        }).catch((e: Error) => {
            if (this._destroyed) return;
            slot.error = e.message;
            slot.state = 'shown';
            const bin = this._mounted.get(index);
            if (bin) this._populateBin(bin, index);
        }).finally(() => {
            this._drawing--;
            this._syncVisible();
        });
    }

    /** A drawn page sizes its slot; the first one also tells the rest what shape to wait in. */
    private _fit(index: number, size: Size): void {
        const slot = this._slots[index];
        const bin = this._mounted.get(index);
        if (bin) {
            bin.set_size(slot.width, slot.height);
            this._populateBin(bin, index);
        }
        const aspect = size.height / size.width;
        if (Math.abs(aspect - this._aspect) >= 0.01) {
            this._aspect = aspect;
            const updatedHeight = Math.round(this._width * aspect);
            for (let i = 0; i < this._slots.length; i++) {
                if (this._slots[i].state !== 'shown') {
                    this._slots[i].height = updatedHeight;
                    const mounted = this._mounted.get(i);
                    if (mounted) mounted.set_size(this._width, updatedHeight);
                }
            }
        }
        this._updateSpacers();
    }

    destroy(): void {
        this._destroyed = true;
        this._mounted.clear();
        // If destroyed before _pdf.info() resolved or after error fallback, _scroll was never parented.
        if (this._scroll.get_parent() === null) this._scroll.destroy();
        this.actor.destroy();
    }
}
