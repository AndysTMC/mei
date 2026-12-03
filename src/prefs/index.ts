/**
 * Preferences layer (`src/prefs/`): GTK4 / libadwaita Settings window process only.
 *
 * Allowed imports: `prefs/`, `client/`, `domain/`, and GTK4/Adwaita `gi://` bindings.
 * Never imports `shell/` or GNOME Shell compositor bindings (`St`, `Clutter`, `Meta`, `Shell`).
 *
 * SPDX-License-Identifier: GPL-3.0-only
 */

export { default } from './prefs.js';
