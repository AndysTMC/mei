/**
 * Settings → General tab: runtime service health, setup wizard re-entry, and global shortcuts.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';
import type Gio from 'gi://Gio';

import type { SetupStatusReply } from '../../domain/contracts/protocol.js';
import { navRow, SettingsTab } from '../base.js';
import { buildShortcutRow } from '../rows.js';

export interface GeneralTabDeps {
    window: Adw.PreferencesWindow;
    gsettings: Gio.Settings;
    onRunSetup: () => void;
}

export class GeneralTab extends SettingsTab {
    private readonly _service: Adw.ActionRow;

    constructor(deps: GeneralTabDeps) {
        super('General', 'preferences-system-symbolic');

        const mei = new Adw.PreferencesGroup({ title: 'Mei' });
        this._service = new Adw.ActionRow({
            title: 'Mei service',
            subtitle: 'Checking…',
            icon_name: 'emblem-system-symbolic',
        });
        const rerun = navRow(
            'Run setup again',
            'Go through the setup steps; nothing changes unless you change it',
            'view-refresh-symbolic',
        );
        rerun.connect('activated', () => deps.onRunSetup());
        mei.add(this._service);
        mei.add(rerun);
        this.page.add(mei);

        const shortcuts = new Adw.PreferencesGroup({ title: 'Shortcuts' });
        for (const [key, label] of [
            ['open-shortcut', 'Open Mei'],
            ['ask-shortcut', 'Ask about this'],
            ['voice-shortcut', 'Talk to Mei'],
            ['stop-computer-shortcut', 'Stop Mei using the computer'],
        ] as const) {
            shortcuts.add(this.track(buildShortcutRow(deps.window, deps.gsettings, key, label)).row);
        }
        this.page.add(shortcuts);
    }

    setServiceStatus(status: SetupStatusReply): void {
        this._service.set_subtitle(serviceSummary(status));
    }
}

function serviceSummary(status: SetupStatusReply): string {
    const service = status.steps.find(step => step.id === 'service');
    if (service?.id !== 'service') return 'Running';
    const keyring = service.keyring === 'missing' ? 'not found' : service.keyring;
    return `Running · version ${service.runtime_version} · keyring ${keyring}`;
}
