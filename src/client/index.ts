/**
 * Client layer (`src/client/`): shared Gio/GLib/Secret adapters (D-Bus transport, settings store,
 * libsecret keyring, structured logger, timer source registry).
 *
 * Allowed imports: `client/`, `domain/`, and non-UI `gi://` (`Gio`, `GLib`, `Secret`).
 * Never imports GNOME Shell (`St`, `Clutter`, `Meta`) or GTK4/Adwaita toolkits.
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

export { RuntimeClient, RuntimeError, type CallOptions } from './dbus/client.js';
export { RuntimeSettings } from './dbus/settings.js';
export { hasProviderApiKey, MIN_API_KEY_LENGTH, saveProviderApiKey, validateProviderApiKey } from './keyring/secretStore.js';
export { Logger, LogLevel, Tag } from './glib/logger.js';
export { SourceSet } from './glib/sources.js';
