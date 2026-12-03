/**
 * Images, fitted to the page; a click shows them at their own size, scrolling, and another click
 * fits them again.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Atk from 'gi://Atk';
import Clutter from 'gi://Clutter';
import Gio from 'gi://Gio';
import St from 'gi://St';

import type { PageContent } from '../popup/largePage.js';
import type { Size } from '../../../domain/state/pageSize.js';
import { baseName, centeredNote, fileActions, ImageTooLargeError, inspectImage, loadPicture, scrolling, type ViewerHost } from './common.js';
import { fileInfoContent } from './fileInfo.js';
import { zoomRoom } from '../../../domain/state/viewerKind.js';

export class ImageContent implements PageContent {
    readonly actor = new St.Bin({ x_expand: true, y_expand: true, x_align: Clutter.ActorAlign.FILL, y_align: Clutter.ActorAlign.FILL });
    readonly actions: St.Widget[];
    readonly title: string;
    private readonly _cancellable = new Gio.Cancellable();
    private _natural: Size | null = null;
    private _zoomed = false;
    private _destroyed = false;

    constructor(private readonly _path: string, private readonly _host: ViewerHost) {
        this.title = baseName(_path);
        this.actions = fileActions(_path, _host);
        this.actor.set_child(centeredNote('Opening…'));
        inspectImage(_path, this._cancellable).then(size => {
            if (this._destroyed) return;
            this._natural = size;
            this._show();
        }).catch((err: unknown) => {
            if (this._destroyed) return;
            const note = err instanceof ImageTooLargeError
                ? 'This image is too large to preview here. Open it in its app.'
                : 'Mei can’t open this image here.';
            this._host.replace(fileInfoContent(_path, _host, note));
        });
    }

    get mode(): string {
        return this._zoomed ? 'zoomed' : 'fitted';
    }

    private _show(): void {
        const target = this._zoomed ? zoomRoom(this._host.bodySize, this._natural) : this._host.bodySize;
        const picture = loadPicture(this._path, target, this._natural);
        const button = new St.Button({ child: picture, can_focus: true, reactive: true, accessible_role: Atk.Role.PUSH_BUTTON,
            accessible_name: this._zoomed ? 'Fit the image' : 'Zoom the image', style_class: 'mei-viewer-image',
            x_align: Clutter.ActorAlign.CENTER, y_align: Clutter.ActorAlign.CENTER });
        button.connect('clicked', () => {
            this._zoomed = !this._zoomed;
            this._show();
        });
        if (!this._zoomed) {
            this.actor.set_child(button);
            return;
        }
        const box = new St.BoxLayout({ x_expand: true, y_expand: true });
        box.add_child(button);
        this.actor.set_child(scrolling(box, true));
    }

    destroy(): void {
        this._destroyed = true;
        this._cancellable.cancel();
        this.actor.destroy();
    }
}
