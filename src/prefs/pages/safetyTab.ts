/**
 * Settings → Safety tab: approval presets, always-allowed grants, retention, and cloud file sharing.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';

import type { RuntimeSettings } from '../../client/dbus/settings.js';
import { APPROVAL_FLOOR } from '../../domain/state/setupText.js';
import { navRow, SettingsTab } from '../base.js';
import { buildApprovalRow, buildCloudFilesRow, buildRetentionRow } from '../rows.js';

export interface SafetyTabDeps {
    window: Adw.PreferencesWindow;
    settings: RuntimeSettings;
    onOpenGrants: () => void;
}

export class SafetyTab extends SettingsTab {
    constructor(deps: SafetyTabDeps) {
        super('Safety', 'security-high-symbolic');

        const approvals = new Adw.PreferencesGroup({ title: 'Approvals', description: APPROVAL_FLOOR });
        const preset = this.track(buildApprovalRow(deps.settings));
        const grantsRow = navRow('Always allowed', 'Things you told Mei it may always do', 'emblem-ok-symbolic');
        grantsRow.connect('activated', () => deps.onOpenGrants());
        approvals.add(preset.row);
        approvals.add(grantsRow);
        this.page.add(approvals);

        const privacy = new Adw.PreferencesGroup({ title: 'Privacy' });
        const retention = this.track(buildRetentionRow(deps.window, deps.settings));
        const cloudFiles = this.track(buildCloudFilesRow(deps.settings));
        privacy.add(retention.row);
        privacy.add(cloudFiles.row);
        this.page.add(privacy);
    }
}
