#!/usr/bin/env bash
# Record Mei's demo in a nested GNOME Shell of its own (1920×1080, headless): never the real session.
# A private home, XDG dirs, runtime dir, session bus, PipeWire with no devices (the Shell's screencast
# needs one), and a throwaway keyring for the model's key, read from .env and never printed.
# Voice comes from a file and goes to a file: nothing opens a microphone or plays a sound.
# Usage: scripts/demo-record.sh [--out <folder>] [scene...]   (no scene: all)
#   --out: a demo folder of its own (default demo/), with its own copy of the scenes (<folder>/demo.py,
#   copied from runtime/tests/e2e/demo.py the first time): edit that copy, not the original.
# Output: <folder>/clips/NN-name.mp4, report.json, logs. Demo folders are kept out of git.
set -euo pipefail

# shellcheck source=lib/nested-session.sh
source "$(cd "$(dirname "$0")" && pwd)/lib/nested-session.sh"

main() {
    local root out py port demo=demo
    root=$(cd "$(dirname "$0")/.." && pwd)
    if [ "${1:-}" = "--out" ]; then demo=${2:?--out needs a folder}; shift 2; fi
    demo=${demo%/}
    case "$demo" in /*|*..*) echo "--out takes a folder inside the repo, like demo-codex"; return 1;; esac
    py="$root/runtime/.venv/bin/python"
    [ -x "$py" ] || { echo "run 'uv sync --extra voice' in runtime/ first"; return 1; }
    mkdir -p "$root/$demo/clips" "$root/$demo/voiceover"
    [ -e "$root/$demo/demo.py" ] || cp "$root/runtime/tests/e2e/demo.py" "$root/$demo/demo.py"
    out=$(mktemp -d -t mei-demo.XXXXXX)
    export MEI_VOICE_MODELS=${MEI_VOICE_MODELS:-$HOME/.cache/mei-spikes/0c/models}
    export MEI_DEMO_DIR="$root/$demo" MEI_DEMO_ENV="$root/.env"

    mei_setup_nested_session "$root" "$out" "$py" locked "$out"
    mkdir -p "$out/voice"
    port=$("$py" -c 'import socket; s=socket.socket(); s.bind(("127.0.0.1", 0)); print(s.getsockname()[1])')
    export MEI_DEMO=1
    export MEI_VOICE_SOURCE_FILE="$out/voice/heard.f32" MEI_VOICE_SINK_FILE="$out/voice/played.f32"

    echo "demo session: $out"
    dbus-run-session -- "$py" "$root/$demo/demo.py" "$out" "$port" "$@" 2>"$root/$demo/demo.stderr"
}

main "$@"
