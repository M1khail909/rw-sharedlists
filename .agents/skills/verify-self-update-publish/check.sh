#!/usr/bin/env bash
set -euo pipefail

script_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
tla_version="1.7.4"
tla_url="https://github.com/tlaplus/tlaplus/releases/download/v${tla_version}/tla2tools.jar"
tla_sha256="936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
cache_dir="${XDG_CACHE_HOME:-$HOME/.cache}/tla2tools"
jar="${TLA2TOOLS:-$cache_dir/tla2tools-${tla_version}.jar}"
java_bin="${JAVA:-java}"

if ! command -v "$java_bin" >/dev/null 2>&1; then
    printf 'Error: Java 11+ is required to run TLC (set JAVA or install openjdk).\n' >&2
    exit 2
fi

if [[ ! -f $jar ]]; then
    mkdir -p "$cache_dir"
    tmp=$(mktemp "$cache_dir/.tla2tools.XXXXXXXX.jar")
    trap 'rm -f -- "$tmp"' EXIT
    curl -fsSL -o "$tmp" "$tla_url"
    printf '%s  %s\n' "$tla_sha256" "$tmp" | sha256sum -c - >/dev/null
    mv -f -- "$tmp" "$jar"
    trap - EXIT
fi

workdir=$(mktemp -d)
trap 'rm -rf -- "$workdir"' EXIT

"$java_bin" -XX:+UseParallelGC -cp "$jar" tlc2.TLC \
    -workers 1 \
    -metadir "$workdir/states" \
    -config "$script_dir/SelfUpdatePublish.cfg" \
    "$script_dir/SelfUpdatePublish.tla"
