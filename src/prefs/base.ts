/**
 * Abstract base classes and shared row helpers for Mei's GTK4/libadwaita Preferences tabs
 * and lazy navigation subpages.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';
import Gtk from 'gi://Gtk';

import type { Disposable } from '../domain/contracts/interfaces.js';

/** Top-level `Adw.PreferencesPage` tab owning child rows and clean teardown. */
export abstract class SettingsTab implements Disposable {
    readonly page: Adw.PreferencesPage;
    protected readonly _disposables: Disposable[] = [];

    protected constructor(title: string, iconName: string) {
        this.page = new Adw.PreferencesPage({ title, icon_name: iconName });
    }

    protected track<T extends Disposable>(item: T): T {
        this._disposables.push(item);
        return item;
    }

    destroy(): void {
        for (const item of this._disposables) item.destroy();
        this._disposables.length = 0;
    }
}

/** Lazy-loaded `Adw.NavigationPage` pushed on demand from a Settings tab. */
export abstract class SettingsSubpage implements Disposable {
    abstract readonly page: Adw.NavigationPage;
    abstract destroy(): void;
}

/** Standard navigation row with a trailing chevron for pushing a Settings subpage. */
export function navRow(title: string, subtitle: string, iconName: string): Adw.ActionRow {
    const row = new Adw.ActionRow({ title, subtitle, icon_name: iconName, activatable: true });
    row.add_suffix(new Gtk.Image({ icon_name: 'go-next-symbolic' }));
    return row;
}
