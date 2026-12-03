/**
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Gio from 'gi://Gio';
import St from 'gi://St';

import { Logger, Tag } from '../../client/glib/logger.js';

export interface ThemedWidgets {
    menuBox?: St.Widget;
    popupItem?: St.Widget;
    container?: St.Widget;
}

/**
 * Monitors the system color scheme and applies dark/light styles
 * to the chat popup widgets.
 */
export class ThemeManager {
    private _settings: Gio.Settings;
    private _signalId: number;
    private _nextCallbackId = 1;
    private _callbacks: Map<number, () => void> = new Map();
    private _isDark: boolean;

    constructor() {
        this._settings = new Gio.Settings({ schema_id: 'org.gnome.desktop.interface' });
        this._isDark = this._settings.get_string('color-scheme') === 'prefer-dark';
        Logger.debug(Tag.Theme, `Initial theme: ${this._isDark ? 'dark' : 'light'}`);
        this._signalId = this._settings.connect('changed::color-scheme', () => {
            const wasDark = this._isDark;
            this._isDark = this._settings.get_string('color-scheme') === 'prefer-dark';
            if (wasDark !== this._isDark) {
                Logger.debug(Tag.Theme, `Theme changed: ${this._isDark ? 'dark' : 'light'}`);
                for (const callback of this._callbacks.values()) {
                    callback();
                }
            }
        });
    }

    get isDark(): boolean {
        return this._isDark;
    }

    /**
     * Toggle `.mei-dark` / `.mei-light` on the popup container (stylesheet.css styles all inner widgets)
     * and override GNOME Shell's PopupMenu wrapper surfaces that sit outside `.mei-container`.
     */
    applyTheme(widgets: ThemedWidgets): void {
        const bg = this._isDark ? '#000000' : '#ffffff';
        if (widgets.menuBox) widgets.menuBox.set_style(`background-color: ${bg};`);
        if (widgets.popupItem) widgets.popupItem.set_style(`background-color: ${bg};`);
        if (widgets.container) {
            widgets.container.remove_style_class_name(this._isDark ? 'mei-light' : 'mei-dark');
            widgets.container.add_style_class_name(this._isDark ? 'mei-dark' : 'mei-light');
        }
    }

    /**
     * Connect a callback to be invoked whenever the theme changes.
     */
    onThemeChanged(callback: () => void): number {
        const signalId = this._nextCallbackId++;
        this._callbacks.set(signalId, callback);
        return signalId;
    }

    disconnect(signalId: number): void {
        if (signalId === 0) return;
        this._callbacks.delete(signalId);
    }

    destroy(): void {
        if (this._signalId && this._settings) {
            this._settings.disconnect(this._signalId);
            this._signalId = 0;
        }

        this._callbacks.clear();
    }
}
