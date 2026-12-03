/**
 * Settings → Assistant tab: Model provider, Memory, Voice, and Using the computer.
 * Each subpage is constructed lazily on first activation so opening Settings triggers no extra RPCs.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';

import { navRow, SettingsTab } from '../base.js';

export interface AssistantTabDeps {
    onOpenProviders: () => void;
    onOpenMemory: () => void;
    onOpenVoice: () => void;
    onOpenComputer: () => void;
}

export class AssistantTab extends SettingsTab {
    constructor(deps: AssistantTabDeps) {
        super('Assistant', 'avatar-default-symbolic');

        const group = new Adw.PreferencesGroup({ title: 'Assistant' });
        const providerRow = navRow('Model provider', 'Ollama, OpenAI, Anthropic, Gemini, and more', 'network-server-symbolic');
        const memoryRow = navRow('Memory', 'What Mei remembers about you', 'user-bookmarks-symbolic');
        const voiceRow = navRow('Voice', 'Talk to Mei and hear it answer', 'audio-input-microphone-symbolic');
        const computerRow = navRow('Using the computer', 'Let Mei press, type, and click in app windows', 'input-mouse-symbolic');

        providerRow.connect('activated', () => deps.onOpenProviders());
        memoryRow.connect('activated', () => deps.onOpenMemory());
        voiceRow.connect('activated', () => deps.onOpenVoice());
        computerRow.connect('activated', () => deps.onOpenComputer());

        for (const row of [providerRow, memoryRow, voiceRow, computerRow]) group.add(row);
        this.page.add(group);
    }
}
