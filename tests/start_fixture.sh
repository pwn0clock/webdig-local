#!/bin/sh
# usage: start_fixture.sh <home-dir> [browser-path] [browser-args-json]   -> writes <home>/config.toml, prints base URL
mkdir -p "$1"; [ -f "$1/pid" ] && kill "$(cat "$1/pid")" 2>/dev/null
nohup python3 "$(dirname "$0")/fixture_site.py" "$1/config.toml" "${2:-}" "${3:-[]}" > "$1/base.txt" 2>"$1/err.txt" &
echo $! > "$1/pid"; sleep 1.5; cat "$1/base.txt"
