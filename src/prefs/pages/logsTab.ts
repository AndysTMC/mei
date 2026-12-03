/**
 * Settings → Logs tab: runtime connection diagnostics and lazy-loaded redacted log viewer.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';

import { BUS_NAME, PROTOCOL_VERSION } from '../../domain/contracts/protocol.js';
import { navRow, SettingsTab } from '../base.js';

export interface LogsTabDeps {
    onOpenLogs: () => void;
}

export class LogsTab extends SettingsTab {
    constructor(deps: LogsTabDeps) {
        super('Logs', 'utilities-terminal-symbolic');

        const diagnostics = new Adw.PreferencesGroup({ title: 'Diagnostics' });
        const logsRow = navRow('Logs', 'What the Mei service has been doing', 'format-justify-left-symbolic');
        logsRow.connect('activated', () => deps.onOpenLogs());
        diagnostics.add(logsRow);
        diagnostics.add(new Adw.ActionRow({
            title: 'Session bus service',
            subtitle: `${BUS_NAME} · protocol ${PROTOCOL_VERSION[0]}.${PROTOCOL_VERSION[1]}`,
            icon_name: 'network-wired-symbolic',
        }));
        this.page.add(diagnostics);
    }
}
