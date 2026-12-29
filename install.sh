#!/bin/sh
set -eu

pdt_version=""
uv_version="0.13.5"

fail() {
    echo "error: $1" >&2
    exit 1
}

download() {
    if command -v curl >/dev/null 2>&1; then
        curl --proto '=https' --tlsv1.2 -fsSL "$1" -o "$2"
    elif command -v wget >/dev/null 2>&1; then
        wget -q -O "$2" "$1"
    else
        fail "this script needs curl or wget. Install one of them, then run the script again."
    fi
}

sha256() {
    if command -v sha256sum >/dev/null 2>&1; then
        line=$(sha256sum "$1")
    elif command -v shasum >/dev/null 2>&1; then
        line=$(shasum -a 256 "$1")
    elif command -v openssl >/dev/null 2>&1; then
        line=$(openssl dgst -sha256 -r "$1")
    else
        fail "this script needs sha256sum, shasum, or openssl to check the uv download."
    fi
    echo "${line%% *}"
}

install_uv() {
    platform="$(uname -s) $(uname -m)"
    if [ "$platform" = "Darwin x86_64" ] && [ "$(sysctl -n hw.optional.arm64 2>/dev/null)" = 1 ]; then
        platform="Darwin arm64"
    fi
    case "$platform" in
        "Darwin arm64") target=aarch64-apple-darwin; sum=743f85035a1996ecb350659e01cd9faea9709829be09b1b4b03c73eaf3c9cd73 ;;
        "Darwin x86_64") target=x86_64-apple-darwin; sum=b0f52b0e3945b4107d89024ea38e625683011fbfc05a0d98f9fa2d6dcee28c66 ;;
        "Linux aarch64" | "Linux arm64") target=aarch64-unknown-linux-musl; sum=7906c79adb21c81abd559841ba76bb1d9af9d791acac7a041b2972e03ae16538 ;;
        "Linux x86_64") target=x86_64-unknown-linux-musl; sum=57ef9d9ccb01fb1bd998df995b0dd221b52f7d7841fbea93f2d4463bf61fb7a9 ;;
        *) fail "this script has no uv for $platform. Install uv (https://docs.astral.sh/uv/), then run the script again." ;;
    esac

    echo "uv is not installed; installing uv $uv_version..."
    tmp=$(mktemp -d)
    trap 'rm -rf "$tmp"' EXIT
    download "https://github.com/astral-sh/uv/releases/download/$uv_version/uv-$target.tar.gz" "$tmp/uv.tar.gz"
    actual=$(sha256 "$tmp/uv.tar.gz")
    [ "$actual" = "$sum" ] || fail "the uv $uv_version download has SHA256 $actual, not $sum."
    tar -xzf "$tmp/uv.tar.gz" -C "$tmp"

    bin="${UV_INSTALL_DIR:-${XDG_BIN_HOME:-$HOME/.local/bin}}"
    mkdir -p "$bin"
    cp "$tmp/uv-$target/uv" "$tmp/uv-$target/uvx" "$bin/"
    uv="$bin/uv"
}

main() {
    if command -v uv >/dev/null 2>&1; then
        uv=$(command -v uv)
    else
        install_uv
    fi

    spec="pdt-cli"
    [ -z "$pdt_version" ] || spec="pdt-cli==$pdt_version"
    "$uv" tool install --upgrade --python 3.12 "$spec"
    "$uv" tool update-shell >/dev/null 2>&1 || true

    pdt="$("$uv" tool dir --bin)/pdt"
    echo
    echo "Installed pdt $("$pdt" --version) at $pdt"
    case ":$PATH:" in
        *":$(dirname -- "$pdt"):"*) echo "Next, run: pdt init my-jobs" ;;
        *) echo "Next, open a new terminal window and run: pdt init my-jobs" ;;
    esac
}

main "$@"
