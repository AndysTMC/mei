/**
 * Shell layer (`src/shell/`): GNOME Shell process only (panel indicator, drop helper, presenters,
 * St/Clutter popup views, markdown renderer, and file viewers).
 *
 * Allowed imports: `shell/`, `client/`, `domain/`, and GNOME Shell `gi://` / `resource://` bindings.
 * Never imports `prefs/` or GTK4/Adwaita (`gi://Gtk`, `gi://Adw`).
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

export { default } from './extension.js';
