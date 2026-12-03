#!/usr/bin/env bash
# End-to-end test in a nested GNOME Shell on a private session bus (Stage 1 chat, Stage 3 agent).
# Nothing touches the real session: a private home and XDG dirs, keyfile GSettings, a stub keyring.
# The driver configures the provider through the runtime, as Settings does.
# Usage: scripts/e2e-stage1.sh [output-dir]
set -euo pipefail

# shellcheck source=lib/nested-session.sh
source "$(cd "$(dirname "$0")" && pwd)/lib/nested-session.sh"

main() {
    local root out py port
    root=$(cd "$(dirname "$0")/.." && pwd)
    out=${1:-$(mktemp -d -t mei-e2e.XXXXXX)}
    py="$root/runtime/.venv/bin/python"
    [ -x "$py" ] || { echo "run 'uv sync' in runtime/ first"; return 1; }
    # Voice (Stage 5): models dir, and files instead of the microphone and speakers (test-only).
    export MEI_VOICE_MODELS=${MEI_VOICE_MODELS:-$HOME/.cache/mei-spikes/0c/models}

    mei_setup_nested_session "$root" "$out" "$py" plain
    # ask-shortcut is unassigned by default (EGO-101); explicitly assign it in this private E2E session.
    GSETTINGS_SCHEMA_DIR="$out/data/gnome-shell/extensions/mei@andystmc.com/schemas" \
        /usr/bin/gsettings set org.gnome.shell.extensions.mei ask-shortcut "['<Super><Alt>a']"
    mkdir -p "$out/home/Music" "$out/home/Downloads" "$out/voice"
    echo "an old file" > "$out/home/Music/old.txt"  # for the approval-card scenario
    # Shadow the system keyring service so the nested session can't reach the real keyring.
    printf '[D-BUS Service]\nName=org.freedesktop.secrets\nExec=/bin/false\n' \
        > "$out/data/dbus-1/services/org.freedesktop.secrets.service"

    port=$("$py" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
    export MEI_ALLOW_FAKE_PROVIDER=1
    export MEI_VOICE_SOURCE_FILE="$out/voice/heard.f32" MEI_VOICE_SINK_FILE="$out/voice/played.f32"

    echo "e2e output: $out"
    dbus-run-session -- "$py" "$root/runtime/tests/e2e/shell_e2e.py" "$out" "$port" 2>"$out/e2e.stderr"
}

main "$@"
