/**
 * Mei's Settings window (GTK 4 / libadwaita), run by GNOME's extension preferences process.
 *
 * Organized into four GNOME HIG tabs (General, Assistant, Safety, Logs) with lazy-built
 * navigation subpages so opening Settings triggers zero unneeded background RPCs. Settings live in
 * the Mei runtime (ADR 0002), reached over D-Bus; keyboard shortcuts are the only GSettings keys.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

import Adw from 'gi://Adw';
import GLib from 'gi://GLib';
import Gtk from 'gi://Gtk';
import { ExtensionPreferences } from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

import { RuntimeClient } from '../client/dbus/client.js';
import { RuntimeSettings } from '../client/dbus/settings.js';
import { Logger, Tag } from '../client/glib/logger.js';
import { SourceSet } from '../client/glib/sources.js';
import { UiTimings } from '../domain/contracts/constants.js';
import type { Disposable } from '../domain/contracts/interfaces.js';
import type { SetupStatusReply } from '../domain/contracts/protocol.js';
import type { SettingsSubpage } from './base.js';
import { AssistantTab } from './pages/assistantTab.js';
import { GeneralTab } from './pages/generalTab.js';
import { LogsTab } from './pages/logsTab.js';
import { SafetyTab } from './pages/safetyTab.js';
import { buildSetupAssistant, type Call, type SetupAssistant } from './setupAssistant.js';
import { ComputerPage } from './subpages/computerPage.js';
import { GrantsPage } from './subpages/grantsPage.js';
import { LogsPage } from './subpages/logsPage.js';
import { MemoryPage } from './subpages/memoryPage.js';
import { ProviderPage } from './subpages/providerPage.js';
import { VoicePage } from './subpages/voicePage.js';

export default class MeiPreferences extends ExtensionPreferences {
    override async fillPreferencesWindow(window: Adw.PreferencesWindow): Promise<void> {
        window.set_title('Mei');
        monochrome(window);
        const client = new RuntimeClient(() => 0); // calls start the runtime if it isn't running
        const call: Call = (method, args, opts) => client.call(method, args, opts);
        const settings = new RuntimeSettings((method, args) => client.call(method, args));
        // Track destruction before the first await so closing the window mid-load tears down cleanly.
        let destroyed = false;
        let cleanup: (() => void) | null = null;
        window.connect('destroy', () => {
            destroyed = true;
            if (cleanup) cleanup();
            else client.destroy();
        });
        try {
            await settings.reload();
        } catch (e) {
            if (!destroyed) {
                client.destroy();
                window.add(unavailablePage(e));
            }
            return;
        }
        if (destroyed) {
            client.destroy();
            return;
        }

        const sources = new SourceSet();
        // Build subpages lazily on first navigation so opening Settings never triggers background
        // VoiceModels / ComputerStatus / ListModels RPCs or polling timers until the user opens them.
        const builtPages: Disposable[] = [];
        const lazyPage = <T extends SettingsSubpage>(build: () => T): (() => T) => {
            let instance: T | null = null;
            return () => {
                if (!instance) {
                    instance = build();
                    builtPages.push(instance);
                }
                return instance;
            };
        };
        const providers = lazyPage(() => new ProviderPage(settings));
        const logs = lazyPage(() => new LogsPage(window, settings));
        const grants = lazyPage(() => new GrantsPage(window, settings));
        const memory = lazyPage(() => new MemoryPage(window, settings));
        const voice = lazyPage(() => new VoicePage(window, settings));
        const computer = lazyPage(() => new ComputerPage(window, settings, call));

        // This window isn't subscribed to the runtime's events (they include every streamed reply),
        // so it reloads whenever it comes back into use; changes made elsewhere then show up.
        const refresh = () => settings.reload().catch(e => Logger.debug(Tag.Prefs, `Reloading settings: ${(e as Error).message}`));
        window.connect('notify::is-active', () => {
            if (window.is_active) void refresh();
        });

        const gsettings = this.getSettings();
        let generalTab!: GeneralTab;
        // Build the setup assistant lazily so opening Settings after setup never starts voice/computer RPCs (UX-102).
        let setupInstance: SetupAssistant | null = null;
        const getSetup = (): SetupAssistant => {
            if (!setupInstance) {
                setupInstance = buildSetupAssistant({
                    window, call, settings, gsettings,
                    openProviders: () => window.push_subpage(providers().page),
                    onStatus: status => generalTab.setServiceStatus(status),
                });
                builtPages.push(setupInstance);
            }
            return setupInstance;
        };

        generalTab = new GeneralTab({
            window,
            gsettings,
            onRunSetup: () => {
                const setup = getSetup();
                setup.restart();
                window.push_subpage(setup.page);
                void setup.refresh();
            },
        });
        const assistantTab = new AssistantTab({
            onOpenProviders: () => {
                window.push_subpage(providers().page);
                void refresh();
            },
            onOpenMemory: () => window.push_subpage(memory().page),
            onOpenVoice: () => window.push_subpage(voice().page),
            onOpenComputer: () => window.push_subpage(computer().page),
        });
        const safetyTab = new SafetyTab({
            window,
            settings,
            onOpenGrants: () => window.push_subpage(grants().page),
        });
        const logsTab = new LogsTab({
            onOpenLogs: () => window.push_subpage(logs().page),
        });

        const tabs = [generalTab, assistantTab, safetyTab, logsTab];
        for (const tab of tabs) window.add(tab.page);

        // Until setup is finished, Settings opens on it (the extension opens Settings once, at the
        // first login after installing). Query SetupStatus directly so completed installs stay lazy.
        void call<SetupStatusReply>('SetupStatus').then(status => {
            if (destroyed) return;
            generalTab.setServiceStatus(status);
            if (status.completed) return;
            const setup = getSetup();
            void setup.refresh();
            window.push_subpage(setup.page);
            if (!status.offered) {
                call('SetupApply', { step: 'offered' }).catch(e =>
                    Logger.warn(Tag.Prefs, `Couldn't record that setup was offered: ${(e as Error).message}`));
            }
        }).catch(e => Logger.debug(Tag.Prefs, `SetupStatus: ${(e as Error).message}`));

        // The popup's connection reloads settings when the runtime comes back; this window has no
        // such connection, so it retries the load itself until an unsaved change goes through.
        let retryId = 0;
        const saveFailed = settings.connect('save-failed', (_s, message) => {
            if (destroyed) return;
            if (!settings.hasUnsaved) {
                window.add_toast(new Adw.Toast({ title: `Couldn’t save setting: ${message}`, timeout: 6 }));
                return;
            }
            window.add_toast(new Adw.Toast({ title: `Not saved yet; Mei will retry when it reconnects (${message})`, timeout: 6 }));
            retryId ||= sources.timeout(UiTimings.SAVE_RETRY_MS, () => {
                settings.reload().then(() => {
                    retryId = sources.remove(retryId);
                }).catch(e => Logger.debug(Tag.Prefs, `Runtime still unavailable: ${(e as Error).message}`));
                return GLib.SOURCE_CONTINUE;
            });
        });

        cleanup = () => {
            sources.destroy();
            settings.disconnect(saveFailed);
            for (const part of [...builtPages, ...tabs]) part.destroy();
            if (!settings.hasUnsaved) {
                client.destroy();
                return;
            }
            // Give just-made edits (including flushed debounced rows) a short bounded drain before closing D-Bus.
            let done = false;
            const finish = (): void => {
                if (done) return;
                done = true;
                if (timerId) {
                    GLib.source_remove(timerId);
                    timerId = 0;
                }
                client.destroy();
            };
            let timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, UiTimings.CLOSE_FLUSH_TIMEOUT_MS, () => {
                timerId = 0;
                finish();
                return GLib.SOURCE_REMOVE;
            });
            settings.flushed().finally(finish);
        };
    }
}

function unavailablePage(error: unknown): Adw.PreferencesPage {
    const page = new Adw.PreferencesPage({ title: 'Mei', icon_name: 'preferences-system-symbolic' });
    page.add(new Adw.PreferencesGroup({
        title: 'The Mei service can’t be reached',
        description: `Mei’s settings live in its service, which didn’t answer: ${error instanceof Error ? error.message : String(error)}`,
    }));
    return page;
}

/**
 * Mei's look is monochrome: in Mei's window only, the system accent becomes the text's own color
 * (the suggested button inverts, as in the popup), and a switch that's on is grey, so its white knob
 * still shows, in light and dark.
 */
const MONOCHROME = {
    light: 'window.mei-prefs { --accent-bg-color: #241f31; --accent-fg-color: #ffffff; --accent-color: #241f31; } '
        + 'window.mei-prefs switch:checked { background-color: #5e5c64; }',
    dark: 'window.mei-prefs { --accent-bg-color: #f6f5f4; --accent-fg-color: #000000; --accent-color: #f6f5f4; } '
        + 'window.mei-prefs switch:checked { background-color: #9a9996; }',
};

function monochrome(window: Adw.PreferencesWindow): void {
    const provider = new Gtk.CssProvider();
    const style = Adw.StyleManager.get_default();
    const load = () => provider.load_from_string(style.dark ? MONOCHROME.dark : MONOCHROME.light);
    load();
    const signal = style.connect('notify::dark', load);
    const display = window.get_display();
    Gtk.StyleContext.add_provider_for_display(display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION);
    window.add_css_class('mei-prefs');
    window.connect('destroy', () => {
        style.disconnect(signal);
        Gtk.StyleContext.remove_provider_for_display(display, provider);
    });
}
