#!/usr/bin/env bash
# Read-only. Capture the PID before a restart and pass it back afterwards.
set -euo pipefail

fail() { echo "Desktop check: $*" >&2; exit 1; }
[[ $# == 0 || ( $# == 1 && $1 =~ ^[0-9]+$ ) ]] || fail "expected an optional previous shell PID"
[[ -n ${WAYLAND_DISPLAY:-} ]] || fail "run in the user's Wayland session"
for tool in omarchy omarchy-shell quickshell pgrep; do
  command -v "$tool" >/dev/null || fail "missing $tool"
done

root=$(cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
plugin="${XDG_CONFIG_HOME:-$HOME/.config}/omarchy/plugins/digitalpals.model-usage"
[[ "$plugin" -ef "$root" ]] || fail "$plugin does not point to this checkout"
shell=/usr/share/omarchy/shell
pid=$(pgrep -u "$(id -u)" -f "(^|/)quickshell .*-p $shell$") || fail "no running Omarchy shell"
[[ $pid =~ ^[0-9]+$ ]] || fail "multiple shells matched"
if (( $# )); then
  [[ $pid != "$1" ]] || fail "the shell still has PID $pid"
  [[ $(omarchy-shell shell ping) == ok ]] || fail "shell did not answer ping"
  targets=$(quickshell ipc -p "$shell" show) || fail "cannot read IPC targets"
  [[ $targets == *digitalpals.model-usage* ]] || fail "widget IPC target is missing"
fi
echo "$pid"
