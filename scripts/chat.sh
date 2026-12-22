#!/usr/bin/env bash
# Start a Pi chat session with the Faberon Chat extension loaded from
# source. Works from any cwd. Any extra arguments are passed through to Pi.
#
#   scripts/chat.sh
#   scripts/chat.sh --help

set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "$script_dir/.." && pwd)"
chat="$repo_root/packages/chat"
pi_bin="$chat/node_modules/.bin/pi"

fail() {
  echo "chat: $*" >&2
  exit 1
}

command -v node >/dev/null 2>&1 || fail "node is not on PATH. Install Node.js 22.24.0+, 24.24.0+, or 26.15.1+."
command -v npm >/dev/null 2>&1 || fail "npm is not on PATH. Install Node.js 22.24.0+, 24.24.0+, or 26.15.1+."

# Matches the engines range in packages/chat/package.json
node -e '
const v = process.versions.node;
const [maj, min, pat] = v.split(/[.-]/).map(Number);
const ok =
  !v.includes("-") &&
  ((maj === 22 && min >= 24) ||
    (maj === 24 && min >= 24) ||
    (maj === 26 && (min > 15 || (min === 15 && pat >= 1))) ||
    maj > 26);
process.exit(ok ? 0 : 1);
' || fail "node $(node --version) is not supported; Faberon Chat requires Node.js 22.24.0+, 24.24.0+, or 26.15.1+."

# This script never installs anything. Dependencies must be set up first.
[ -x "$pi_bin" ] || fail "chat dependencies missing. Set up first: npm --prefix packages/chat ci --legacy-peer-deps"

exec "$pi_bin" -e "$chat/src/index.ts" "$@"
