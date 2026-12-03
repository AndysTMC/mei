#!/usr/bin/env bash
# Mei installer. Per-user: it never uses sudo and writes only under your home directory.
#
#   curl -fsSL https://raw.githubusercontent.com/AndysTMC/Mei/main/install.sh | bash
#   bash install.sh [--check] [--wheel FILE] [--uninstall [--purge]]
#
#   --check      check the system and change nothing
#   --wheel F    install from a local mei-runtime wheel instead of downloading the release
#   --uninstall  remove the service and the extension; --purge also deletes conversations,
#                settings, and API keys
#
# Re-running it upgrades in place. The whole body is one function called on the last line, so a
# cut-off download runs nothing.

main() {
    set -euo pipefail
    local MEI_VERSION=0.1.0
    local MEI_WHEEL_SHA256=  # set by scripts/build-release.sh; empty in a source checkout
    local MEI_CONSTRAINTS_SHA256=  # pinned dependency constraints from runtime/uv.lock
    local UV_VERSION=0.11.32
    local UV_SHA256_X86_64=  # uv's published checksums for UV_VERSION, set by scripts/build-release.sh
    local UV_SHA256_AARCH64=
    local RELEASES=https://github.com/AndysTMC/Mei/releases/download

    local mode=install purge=0 wheel=""
    while [ $# -gt 0 ]; do
        case "$1" in
            --check) mode=check ;;
            --uninstall) mode=uninstall ;;
            --purge) purge=1 ;;
            --wheel) wheel=${2:?--wheel needs a file}; shift ;;
            -h|--help) echo "usage: install.sh [--check] [--wheel FILE] [--uninstall [--purge]]"; return 0 ;;
            *) echo "unknown option: $1" >&2; return 2 ;;
        esac
        shift
    done

    if [ "$(id -u)" = 0 ]; then
        echo "Run the Mei installer as your own user, not as root (it installs only for you)." >&2
        return 1
    fi

    local tool_bin="$HOME/.local/bin"
    if [ "$mode" = uninstall ]; then
        uninstall_mei
        return
    fi

    if [ "${MEI_INSTALL_SKIP_CHECK:-}" != 1 ]; then  # skipped only by scripts/install-test.sh
        check_system || return
    fi
    [ "$mode" = check ] && return 0

    local work  # downloads land here; removed however the script ends
    work=$(mktemp -d)
    trap "rm -rf $(printf %q "$work")" EXIT
    ensure_uv
    install_runtime
    local bin
    bin=$("$(uv_cmd)" tool dir --bin)
    "$bin/mei-runtime" install
}

# ── System check ─────────────────────────────────────────────────────────────

have() { command -v "$1" >/dev/null 2>&1; }

check_system() {
    local missing=() problems=() ver state

    ok() { printf '  ok    %s\n' "$1"; }
    miss() { printf '  MISS  %s\n' "$1"; missing+=("$2"); }
    fail() { printf '  FAIL  %s\n' "$1"; problems+=("$1"); }

    echo "Checking this system for Mei $MEI_VERSION"
    ver=$(gnome-shell --version 2>/dev/null | awk '{print $3}') || true
    if [ -z "$ver" ]; then
        fail "GNOME Shell not found (Mei is a GNOME extension)"
    elif [ "${ver%%.*}" -eq 50 ] 2>/dev/null; then
        ok "GNOME Shell $ver"
    elif [ "${ver%%.*}" -gt 50 ] 2>/dev/null && [ "${MEI_ALLOW_UNSUPPORTED_SHELL:-}" = 1 ]; then
        printf '  note  GNOME Shell %s (Mei manifest targets GNOME Shell 50; proceeding because MEI_ALLOW_UNSUPPORTED_SHELL=1)\n' "$ver"
    else
        fail "GNOME Shell $ver (Mei currently supports GNOME Shell 50 only)"
    fi
    if [ "${XDG_SESSION_TYPE:-}" = wayland ]; then
        ok "Wayland session"
    else
        fail "session type '${XDG_SESSION_TYPE:-unknown}' (Mei needs a Wayland session; run this from your desktop)"
    fi
    state=$(/usr/bin/systemctl --user is-system-running 2>/dev/null) || true
    case "$state" in
        running|degraded|starting) ok "systemd user manager" ;;
        *) fail "no systemd user manager for this session" ;;
    esac
    # System tools by absolute path: the ones on PATH may be Homebrew's, Nix's, or conda's.
    if [ -x /usr/bin/gsettings ] && [ -x /usr/bin/gdbus ]; then ok "GLib tools (/usr/bin/gsettings, gdbus)"; else miss "GLib tools (gsettings, gdbus)" glibbin; fi
    if [ -x /usr/bin/dconf ]; then ok "dconf"; else miss "dconf" dconf; fi
    if /usr/bin/gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
        --method org.freedesktop.DBus.ListActivatableNames 2>/dev/null | grep -q "'org.freedesktop.secrets'" ||
       /usr/bin/gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
        --method org.freedesktop.DBus.NameHasOwner org.freedesktop.secrets 2>/dev/null | grep -q true; then
        ok "keyring (Secret Service)"
    else
        printf '  note  keyring (Secret Service) not found — local models work without it; cloud API keys need: %s\n' \
            "$(package_hint keyring)"
    fi
    if ! have curl && { [ -z "$wheel" ] || [ ! -x "$(uv_cmd)" ]; }; then miss "curl (to download Mei and uv)" curl; fi
    # Sandbox probe (OPS-03): sandboxed commands & PDF extraction need bubblewrap with --ro-bind-fd/--bind-fd (>= 0.10).
    local bwrap_help=""
    if [ -x /usr/bin/bwrap ]; then
        bwrap_help=$(/usr/bin/bwrap --help 2>&1 || true)
    fi
    if [ -x /usr/bin/bwrap ] && grep -q -- '--ro-bind-fd' <<<"$bwrap_help" && grep -q -- '--bind-fd' <<<"$bwrap_help"; then
        ok "bubblewrap sandbox (descriptor binds supported)"
    else
        printf '  note  bubblewrap >= 0.10 with --ro-bind-fd/--bind-fd not found — chat works, but sandboxed commands and PDFs will be unavailable\n'
    fi
    # Optional: computer use runs its desktop worker on the system's Python, in a jail (decision 0022).
    local computer=()
    [ -x /usr/bin/bwrap ] || computer+=(bubblewrap)
    [ -x /usr/bin/xdg-dbus-proxy ] || computer+=(xdg-dbus-proxy)
    /usr/bin/python3 -c 'import gi; gi.require_version("Atspi", "2.0"); gi.require_version("Gst", "1.0")
from gi.repository import Gst; Gst.init(None); assert Gst.ElementFactory.find("pipewiresrc")' 2>/dev/null ||
        computer+=("PyGObject with AT-SPI and GStreamer's PipeWire plugin (python3-gi gir1.2-atspi-2.0 gstreamer1.0-pipewire)")
    if [ ${#computer[@]} -eq 0 ]; then
        ok "computer use (optional)"
    else
        printf '  note  computer use (optional) needs: %s\n' "${computer[*]}"
    fi

    if [ ${#problems[@]} -gt 0 ]; then
        echo; echo "Mei can't be installed here:"; printf '  - %s\n' "${problems[@]}"
        return 1
    fi
    if [ ${#missing[@]} -gt 0 ]; then
        echo; echo "Install the missing packages, then run the installer again:"
        echo "  $(package_hint "${missing[@]}")"
        return 1
    fi
    echo "  all requirements met"
}

package_hint() {
    local id like k pkgs=""
    id=$(. /etc/os-release 2>/dev/null && echo "${ID:-}") || true
    like=$(. /etc/os-release 2>/dev/null && echo "${ID_LIKE:-}") || true
    local -A deb=([glibbin]=libglib2.0-bin [dconf]=dconf-cli [keyring]=gnome-keyring [curl]=curl)
    local -A rpm=([glibbin]=glib2 [dconf]=dconf [keyring]=gnome-keyring [curl]=curl)
    local -A arch=([glibbin]=glib2 [dconf]=dconf [keyring]=gnome-keyring [curl]=curl)
    local -A suse=([glibbin]=glib2-tools [dconf]=dconf [keyring]=gnome-keyring [curl]=curl)
    case " $id $like " in
        *" debian "*|*" ubuntu "*) for k in "$@"; do pkgs+=" ${deb[$k]}"; done; echo "sudo apt install$pkgs" ;;
        *" fedora "*|*" rhel "*) for k in "$@"; do pkgs+=" ${rpm[$k]}"; done; echo "sudo dnf install$pkgs" ;;
        *" arch "*) for k in "$@"; do pkgs+=" ${arch[$k]}"; done; echo "sudo pacman -S$pkgs" ;;
        *" suse "*|*" opensuse "*) for k in "$@"; do pkgs+=" ${suse[$k]}"; done; echo "sudo zypper install$pkgs" ;;
        *) echo "(install them with your distribution's package manager)" ;;
    esac
}

# ── uv and the runtime ───────────────────────────────────────────────────────

uv_cmd() {
    if command -v uv >/dev/null 2>&1; then command -v uv; else echo "$tool_bin/uv"; fi
}

# Gets the uv program itself (no install script is run): a pinned version from uv's GitHub
# releases, checked against a checksum pinned in this file, unpacked into ~/.local/bin.
ensure_uv() {
    [ -x "$(uv_cmd)" ] && return 0
    local target sha binary
    case "$(uname -m)" in
        x86_64) target=x86_64-unknown-linux-gnu; sha=$UV_SHA256_X86_64 ;;
        aarch64|arm64) target=aarch64-unknown-linux-gnu; sha=$UV_SHA256_AARCH64 ;;
        *) echo "uv is needed and this installer can't get it for $(uname -m); install uv" \
                "(https://docs.astral.sh/uv/), then run the installer again." >&2; return 1 ;;
    esac
    if [ -z "$sha" ]; then
        echo "uv is needed, and this install.sh has no pinned checksum for it (it isn't from a release)." >&2
        echo "Install uv (https://docs.astral.sh/uv/), then run the installer again." >&2
        return 1
    fi
    echo "Downloading uv $UV_VERSION"
    curl -fsSL --proto '=https' --tlsv1.2 -o "$work/uv.tar.gz" \
        "https://github.com/astral-sh/uv/releases/download/$UV_VERSION/uv-$target.tar.gz"
    if [ "$(sha256sum "$work/uv.tar.gz" | cut -d' ' -f1)" != "$sha" ]; then
        echo "The uv download doesn't match its pinned checksum; nothing was installed." >&2
        return 1
    fi
    mkdir -p "$work/uv" "$tool_bin"
    tar -xzf "$work/uv.tar.gz" -C "$work/uv"
    binary=$(find "$work/uv" -type f -name uv | head -n 1)
    [ -n "$binary" ] || { echo "The uv download has no uv program in it." >&2; return 1; }
    install -m 0755 "$binary" "$tool_bin/uv"
    echo "Installed uv into $tool_bin"
}

stop_running_runtime() {
    # Stop Mei cleanly whether managed by systemd or started via plain D-Bus activation (OPS-102).
    if [ -x /usr/bin/systemctl ]; then
        /usr/bin/systemctl --user stop mei-runtime.service >/dev/null 2>&1 || true
    fi
    if [ -x /usr/bin/gdbus ]; then
        local owner pid
        owner=$(/usr/bin/gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
            --method org.freedesktop.DBus.GetNameOwner com.andystmc.Mei1 2>/dev/null \
            | sed -n "s/.*'\([^']*\)'.*/\1/p") || true
        if [ -n "${owner:-}" ]; then
            pid=$(/usr/bin/gdbus call --session --dest org.freedesktop.DBus --object-path /org/freedesktop/DBus \
                --method org.freedesktop.DBus.GetConnectionUnixProcessID "$owner" 2>/dev/null \
                | sed -n 's/.*[[:space:]]\([0-9][0-9]*\),).*/\1/p') || true
            if [ -n "${pid:-}" ] && [ "$pid" -gt 1 ] && [ -r "/proc/$pid/cmdline" ] \
                && tr '\0' ' ' < "/proc/$pid/cmdline" | grep -q ' -m mei serve'; then
                kill -TERM "$pid" 2>/dev/null || true
                for _ in $(seq 1 50); do
                    kill -0 "$pid" 2>/dev/null || break
                    sleep 0.1
                done
            fi
        fi
    fi
}

install_runtime() {
    local file file_uri constraints="" uv_extra=() tool_python
    if [ -n "$wheel" ]; then
        [ -f "$wheel" ] || { echo "no such file: $wheel" >&2; return 1; }
        local src_dir src_base
        src_dir=$(cd "$(dirname "$wheel")" && pwd)
        src_base=$(basename "$wheel")
        # Stage into space-free $work so uv handles wheel and constraints paths with spaces cleanly (OPS-103).
        file="$work/$src_base"
        cp "$src_dir/$src_base" "$file"
        if [ -f "$src_dir/constraints.txt" ]; then
            constraints="$work/constraints.txt"
            cp "$src_dir/constraints.txt" "$constraints"
        fi
        echo "Installing mei-runtime from $src_dir/$src_base"
    else
        if [ -z "$MEI_WHEEL_SHA256" ]; then
            echo "This install.sh isn't from a release (no pinned checksum)." >&2
            echo "Build one with scripts/build-release.sh, or pass --wheel FILE." >&2
            return 1
        fi
        file="$work/mei_runtime-$MEI_VERSION-py3-none-any.whl"
        echo "Downloading mei-runtime $MEI_VERSION"
        curl -fsSL --proto '=https' --tlsv1.2 -o "$file" "$RELEASES/v$MEI_VERSION/$(basename "$file")"
        if [ "$(sha256sum "$file" | cut -d' ' -f1)" != "$MEI_WHEEL_SHA256" ]; then
            echo "The download doesn't match the published checksum; nothing was installed." >&2
            return 1
        fi
        if [ -n "$MEI_CONSTRAINTS_SHA256" ]; then
            constraints="$work/constraints.txt"
            curl -fsSL --proto '=https' --tlsv1.2 -o "$constraints" "$RELEASES/v$MEI_VERSION/constraints.txt"
            if [ "$(sha256sum "$constraints" | cut -d' ' -f1)" != "$MEI_CONSTRAINTS_SHA256" ]; then
                echo "The dependency constraints don't match their published checksum; nothing was installed." >&2
                return 1
            fi
        fi
    fi
    if [ -n "$constraints" ]; then
        uv_extra=(--constraints "$constraints")
    fi
    # Stop any running runtime before replacing its uv tool environment (OPS-102).
    stop_running_runtime
    # Percent-encode spaces/percent for PEP 508 direct-URL wheel references (OPS-103).
    file_uri=${file//%/%25}
    file_uri=${file_uri// /%20}
    # With voice's engine (the `voice` extra, ~35 MB); where it has no build, Mei installs without voice.
    if ! "$(uv_cmd)" tool install --quiet --force --reinstall-package mei-runtime --python '>=3.12' \
        "${uv_extra[@]}" "mei-runtime[voice] @ file://$file_uri"; then
        echo "Voice's engine couldn't be installed here; installing Mei without voice." >&2
        "$(uv_cmd)" tool install --quiet --force --reinstall-package mei-runtime --python '>=3.12' \
            "${uv_extra[@]}" "$file"
    fi
    # Verify the runtime's SQLite supports FTS5 contentless-delete before modifying user services (OPS-106).
    tool_python="$("$(uv_cmd)" tool dir)/mei-runtime/bin/python"
    if [ -x "$tool_python" ]; then
        if ! "$tool_python" -c "import sqlite3; c=sqlite3.connect(':memory:'); c.execute(\"CREATE VIRTUAL TABLE t USING fts5(x, content='', contentless_delete=1)\")" >/dev/null 2>&1; then
            echo "The installed Python's SQLite lacks FTS5 contentless-delete support required by Mei." >&2
            return 1
        fi
    fi
}

uninstall_mei() {
    local uv bin
    uv=$(uv_cmd)
    if [ -x "$uv" ]; then bin=$("$uv" tool dir --bin); fi
    if [ -n "${bin:-}" ] && [ -x "$bin/mei-runtime" ]; then
        if [ "$purge" = 1 ]; then
            if ! "$bin/mei-runtime" uninstall --purge; then
                echo "mei-runtime was kept so you can retry: install.sh --uninstall --purge" >&2
                return 1
            fi
        else
            "$bin/mei-runtime" uninstall
        fi
        "$uv" tool uninstall --quiet mei-runtime
        echo "removed the mei-runtime tool"
        return 0
    fi
    if [ "$purge" = 1 ]; then
        purge_residual_data
        return
    fi
    echo "mei-runtime isn't installed for this user; nothing to remove."
}

purge_residual_data() {
    local data_home config_home cache_home data_dir workspaces ext unit dbus_svc removed=0
    local resolved_dir lock_parent lock_base sibling_lock default_resolved
    data_home="${XDG_DATA_HOME:-$HOME/.local/share}"
    config_home="${XDG_CONFIG_HOME:-$HOME/.config}"
    cache_home="${XDG_CACHE_HOME:-$HOME/.cache}"
    data_dir="${MEI_DATA_DIR:-$data_home/mei}"
    workspaces="$cache_home/mei/workspaces"
    ext="$data_home/gnome-shell/extensions/mei@andystmc.com"
    unit="$config_home/systemd/user/mei-runtime.service"
    dbus_svc="$data_home/dbus-1/services/com.andystmc.Mei1.service"

    if [ -L "$data_dir" ]; then
        echo "error: refusing to purge symlinked data directory $data_dir" >&2
        return 1
    fi
    if [ -d "$data_dir" ]; then
        if ! have flock; then
            echo "error: flock is required to safely purge $data_dir; refusing to delete without writer lock" >&2
            return 1
        fi
        resolved_dir=$(cd "$data_dir" && pwd -P)
        lock_parent=$(dirname "$resolved_dir")
        lock_base=$(basename "$resolved_dir")
        sibling_lock="$lock_parent/.${lock_base}.mei.lock"
        if [ -n "${MEI_DATA_DIR:-}" ]; then
            default_resolved=""
            if [ -d "$data_home" ]; then
                default_resolved="$(cd "$data_home" && pwd -P)/mei"
            fi
            if [ "$resolved_dir" != "$default_resolved" ] && [ ! -e "$resolved_dir/mei.db" ] && [ ! -e "$resolved_dir/mei.db.lock" ]; then
                if [ -n "$(ls -A "$resolved_dir" 2>/dev/null)" ]; then
                    echo "error: refusing to purge $data_dir because MEI_DATA_DIR does not look like a Mei data directory" >&2
                    return 1
                fi
            fi
        fi
        local purge_lock_rc=0
        (
            exec 9<>"$sibling_lock"
            flock -n 9 || exit 42
            if [ -f "$resolved_dir/mei.db.lock" ]; then
                exec 8<>"$resolved_dir/mei.db.lock"
                flock -n 8 || exit 42
            fi
            rm -rf "$resolved_dir"
        ) || purge_lock_rc=$?
        if [ "$purge_lock_rc" -eq 42 ]; then
            echo "error: Mei's runtime is still running, so its data in $data_dir was kept; stop it and retry --uninstall --purge" >&2
            return 1
        elif [ "$purge_lock_rc" -ne 0 ]; then
            echo "error: couldn't delete Mei's data in $data_dir (exit $purge_lock_rc)" >&2
            return 1
        fi
        echo "deleted Mei's data in $data_dir"
        removed=1
    fi
    if [ -x /usr/bin/systemctl ]; then
        /usr/bin/systemctl --user stop mei-runtime.service >/dev/null 2>&1 || true
    fi
    if [ -L "$workspaces" ]; then
        rm -f "$workspaces"
        echo "removed $workspaces"
        removed=1
    elif [ -d "$workspaces" ]; then
        rm -rf "$workspaces"
        echo "deleted $workspaces"
        removed=1
    fi
    if [ -L "$cache_home/mei/.trash" ]; then
        rm -f "$cache_home/mei/.trash"
        echo "removed $cache_home/mei/.trash"
        removed=1
    elif [ -d "$cache_home/mei/.trash" ]; then
        rm -rf "$cache_home/mei/.trash"
        echo "deleted $cache_home/mei/.trash"
        removed=1
    fi
    rmdir "$cache_home/mei" 2>/dev/null || true
    for path in "$unit" "$dbus_svc"; do
        if [ -e "$path" ] || [ -L "$path" ]; then
            rm -f "$path"
            echo "removed $path"
            removed=1
        fi
    done
    if [ -L "$ext" ]; then
        rm -f "$ext"
        echo "removed $ext"
        removed=1
    elif [ -d "$ext" ]; then
        rm -rf "$ext"
        echo "removed $ext"
        removed=1
    fi
    if [ -x /usr/bin/gsettings ]; then
        local cur_ext updated_ext
        cur_ext=$(/usr/bin/gsettings get org.gnome.shell enabled-extensions 2>/dev/null || true)
        if [[ "$cur_ext" == *"'mei@andystmc.com'"* ]] && have python3; then
            updated_ext=$(python3 -c "import ast, sys
raw = sys.argv[1].strip().removeprefix('@as').strip()
vals = [v for v in ast.literal_eval(raw) if v != 'mei@andystmc.com']
print('[' + ', '.join(repr(v) for v in vals) + ']' if vals else '@as []')" "$cur_ext" 2>/dev/null || true)
            if [ -n "$updated_ext" ]; then
                /usr/bin/gsettings set org.gnome.shell enabled-extensions "$updated_ext" 2>/dev/null || true
            fi
        fi
    fi
    if [ -x /usr/bin/dconf ]; then
        /usr/bin/dconf reset -f /org/gnome/shell/extensions/mei/ 2>/dev/null || true
    fi
    if [ "$removed" = 0 ]; then
        echo "mei-runtime isn't installed and no Mei data was found; nothing to remove."
    else
        echo "note: mei-runtime was already uninstalled, so any saved API keys in your keyring were not removed automatically; delete them in Passwords and Keys if needed."
    fi
}

main "$@"
