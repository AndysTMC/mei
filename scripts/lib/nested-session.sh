#!/usr/bin/env bash
# Shared private nested GNOME Shell session setup for e2e-stage1.sh, e2e-computer.sh, and demo-record.sh.
# Nothing ever touches the real user session: private HOME, XDG dirs, short /tmp XDG_RUNTIME_DIR,
# keyfile GSettings, and cleanup trap unmounting lingering private FUSE mounts.

mei_setup_nested_session() {
    local root=$1 out=$2 py=$3
    local build_mode=${4:-plain}   # plain | locked
    local extra_cleanup=${5:-}     # optional extra path to rm -rf on EXIT

    mkdir -p "$out"/data/gnome-shell/extensions "$out"/data/dbus-1/services "$out"/config "$out"/state "$out"/cache \
        "$out"/home
    if [ "$build_mode" = "locked" ]; then
        local lock_key lock_file
        lock_key=$(printf '%s' "$root" | sha256sum | cut -c1-12)
        lock_file="${TMPDIR:-/tmp}/mei-build-${lock_key}.lock"
        (
            flock 9
            cd "$root" && npm run build:dev >/dev/null
            rm -rf "$out/data/gnome-shell/extensions/mei@andystmc.com"
            cp -a "$root/dist" "$out/data/gnome-shell/extensions/mei@andystmc.com"
        ) 9>"$lock_file"
    else
        (cd "$root" && npm run build:dev >/dev/null)
        rm -rf "$out/data/gnome-shell/extensions/mei@andystmc.com"
        cp -a "$root/dist" "$out/data/gnome-shell/extensions/mei@andystmc.com"
    fi

    local quoted_py
    quoted_py=$("$py" -c 'import shlex, sys; print(shlex.quote(sys.argv[1]))' "$py")
    printf '[D-BUS Service]\nName=com.andystmc.Mei1\nExec=%s -m mei serve\n' "$quoted_py" \
        > "$out/data/dbus-1/services/com.andystmc.Mei1.service"

    export HOME="$out/home" XDG_DATA_HOME="$out/data" XDG_CONFIG_HOME="$out/config" XDG_STATE_HOME="$out/state" \
        XDG_CACHE_HOME="$out/cache"
    export GSETTINGS_BACKEND=keyfile MEI_DATA_DIR="$out/mei" MEI_DEV_HOOKS=1 MEI_LOG_LEVEL=info
    unset DISPLAY WAYLAND_DISPLAY PIPEWIRE_REMOTE PIPEWIRE_RUNTIME_DIR PULSE_SERVER PULSE_RUNTIME_PATH

    /usr/bin/gsettings set org.gnome.shell disable-user-extensions false
    /usr/bin/gsettings set org.gnome.shell enabled-extensions "['mei@andystmc.com']"

    local run
    run=$(mktemp -d /tmp/mei-rt.XXXXXX)
    chmod 700 "$run"
    export XDG_RUNTIME_DIR="$run"

    local extra_rm=""
    if [ -n "$extra_cleanup" ]; then
        extra_rm="rm -rf $(printf %q "$extra_cleanup") 2>/dev/null || true;"
    fi
    # The session's own daemons (AT-SPI, GVFS, xdg-document-portal) may still be exiting after the
    # bus shuts down: unmount private FUSE mounts and retry briefly, preserving the test exit code.
    trap "status=\$?
        for _ in 1 2 3 4 5; do
            fusermount3 -uz $(printf %q "$run/doc") 2>/dev/null || true
            fusermount3 -uz $(printf %q "$run/gvfs") 2>/dev/null || true
            rm -rf $(printf %q "$run") 2>/dev/null && break
            sleep 1
        done
        if [ -e $(printf %q "$run") ]; then echo \"warning: couldn't remove $run\" >&2; fi
        $extra_rm
        exit \$status" EXIT
}
