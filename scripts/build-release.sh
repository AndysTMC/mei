#!/usr/bin/env bash
# Build a release: the production extension bundled into the mei-runtime wheel, plus an install.sh
# pinned to that wheel's version and sha256 and to uv's published checksums for its pinned uv.
# Output goes to release/ (or the given directory). MEI_RELEASE_OFFLINE=1 skips fetching uv's
# checksums (for tests; that install.sh then can't install uv itself).
# Usage: scripts/build-release.sh [out-dir]
set -euo pipefail

main() {
    local root out version wheel sha
    root=$(cd "$(dirname "$0")/.." && pwd)
    out=$(mkdir -p "${1:-$root/release}" && cd "${1:-$root/release}" && pwd)
    version=$(sed -n 's/^version = "\(.*\)"$/\1/p' "$root/runtime/pyproject.toml")
    wheel="mei_runtime-$version-py3-none-any.whl"

    (cd "$root" && npm run build >/dev/null && node scripts/check-bundle.js)
    local bundle="$root/runtime/src/mei/extension"
    local license_copy="$root/runtime/src/mei/LICENSE"
    rm -rf "$bundle" "$license_copy"
    trap "rm -rf $(printf %q "$bundle") $(printf %q "$license_copy")" EXIT  # never leave build copies in the source tree
    cp -a "$root/dist" "$bundle"
    cp "$root/LICENSE" "$license_copy"
    rm -f "$out/$wheel" "$out/constraints.txt"
    (cd "$root/runtime" && uv build --wheel --out-dir "$out" >/dev/null \
        && uv export --frozen --no-dev --no-emit-project --extra voice --no-hashes -o "$out/constraints.txt" >/dev/null)

    sha=$(sha256sum "$out/$wheel" | cut -d' ' -f1)
    local csha uv_version uv_x86="" uv_arm=""
    csha=$(sha256sum "$out/constraints.txt" | cut -d' ' -f1)
    uv_version=$(sed -n 's/^[[:space:]]*local UV_VERSION=\([0-9.]*\)$/\1/p' "$root/install.sh")
    [ -n "$uv_version" ] || { echo "couldn't read UV_VERSION from install.sh" >&2; return 1; }
    if [ "${MEI_RELEASE_OFFLINE:-}" != 1 ]; then
        uv_x86=$(uv_checksum "$uv_version" x86_64-unknown-linux-gnu)
        uv_arm=$(uv_checksum "$uv_version" aarch64-unknown-linux-gnu)
    fi
    sed -e "s/^\([[:space:]]*local MEI_VERSION=\).*/\1$version/" \
        -e "s/^\([[:space:]]*local MEI_WHEEL_SHA256=\).*/\1$sha/" \
        -e "s/^\([[:space:]]*local MEI_CONSTRAINTS_SHA256=\).*/\1$csha/" \
        -e "s/^\([[:space:]]*local UV_SHA256_X86_64=\).*/\1$uv_x86/" \
        -e "s/^\([[:space:]]*local UV_SHA256_AARCH64=\).*/\1$uv_arm/" \
        "$root/install.sh" > "$out/install.sh"
    grep -q "local MEI_VERSION=$version$" "$out/install.sh" || { echo "failed to pin MEI_VERSION" >&2; return 1; }
    grep -q "local MEI_WHEEL_SHA256=$sha$" "$out/install.sh" || { echo "failed to pin MEI_WHEEL_SHA256" >&2; return 1; }
    grep -q "local MEI_CONSTRAINTS_SHA256=$csha$" "$out/install.sh" || { echo "failed to pin MEI_CONSTRAINTS_SHA256" >&2; return 1; }
    chmod +x "$out/install.sh"
    (cd "$out" && sha256sum "$wheel" constraints.txt install.sh > SHA256SUMS)
    echo "built $out/$wheel ($sha)"
    echo "      $out/constraints.txt ($csha)"
    echo "      $out/install.sh"
}

# The sha256 uv publishes next to its release archive for one target; fails unless it is 64 hex digits.
uv_checksum() {
    local sum
    sum=$(curl -fsSL --proto '=https' --tlsv1.2 \
        "https://github.com/astral-sh/uv/releases/download/$1/uv-$2.tar.gz.sha256" | cut -d' ' -f1)
    [[ $sum =~ ^[0-9a-f]{64}$ ]] || { echo "unexpected checksum for uv $1 ($2): $sum" >&2; return 1; }
    echo "$sum"
}

main "$@"
