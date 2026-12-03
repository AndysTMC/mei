#!/usr/bin/env bash
# End-to-end test of computer use (Stage 6) in a nested GNOME Shell. Nothing touches the real session:
# a private home, XDG and runtime dirs, keyfile GSettings, a private session bus, a private unlocked
# keyring (the screen session's restore token goes there), and PipeWire with no devices.
# Usage: scripts/e2e-computer.sh [output-dir]
set -euo pipefail

# shellcheck source=lib/nested-session.sh
source "$(cd "$(dirname "$0")" && pwd)/lib/nested-session.sh"

main() {
    local root out py
    root=$(cd "$(dirname "$0")/.." && pwd)
    out=${1:-$(mktemp -d -t mei-e2e-computer.XXXXXX)}
    py="$root/runtime/.venv/bin/python"
    [ -x "$py" ] || { echo "run 'uv sync' in runtime/ first"; return 1; }

    mei_setup_nested_session "$root" "$out" "$py" plain
    export MEI_ALLOW_FAKE_PROVIDER=1
    /usr/bin/gsettings set org.gnome.desktop.interface toolkit-accessibility true

    echo "e2e (computer use) output: $out"
    dbus-run-session -- bash -c 'echo -n test | gnome-keyring-daemon --unlock --components=secrets --daemonize \
        >/dev/null 2>&1; exec /usr/bin/python3 "$0" "$1"' "$root/runtime/tests/e2e/computer_e2e.py" "$out" \
        2>"$out/e2e.stderr"
}

main "$@"
