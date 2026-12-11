#!/bin/bash
# Run by ~/Desktop/FRIDAY.app. Builds the desktop app when its sources have
# changed, then opens it. The app itself starts the backend and Ollama.
set -u
export PATH="$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP="$ROOT/src-tauri/target/release/bundle/macos/FRIDAY.app"
BINARY="$APP/Contents/MacOS"

notify() {
  /usr/bin/osascript -e "display notification \"$1\" with title \"FRIDAY\"" >/dev/null 2>&1
}

die() {
  echo "ERROR: $1"
  /usr/bin/osascript -e "display dialog \"$1\" with title \"FRIDAY\" buttons {\"OK\"} default button 1 with icon stop" >/dev/null 2>&1
  exit 1
}

echo "--- $(date) launcher"

if pgrep -f "$BINARY/" >/dev/null; then
  exec /usr/bin/open "$APP"
fi

# The app would silently talk to whatever already listens on its backend port.
owner="$(lsof -nP -iTCP:8765 -sTCP:LISTEN -t 2>/dev/null | head -n 1)"
if [[ -n "$owner" ]]; then
  die "Port 8765 is already in use (process $owner). Quit JARVIS or any other copy of FRIDAY, then try again."
fi

if [[ ! -d "$APP" ]] || [[ -n "$(find "$ROOT/frontend" "$ROOT/src-tauri/src" "$ROOT/src-tauri/icons" \
    "$ROOT/src-tauri/tauri.conf.json" "$ROOT/src-tauri/Cargo.toml" "$ROOT/src-tauri/Info.plist" \
    -type f -newer "$APP" -print -quit)" ]]; then
  command -v cargo >/dev/null || die "Rust (cargo) is not installed, so FRIDAY cannot be built."
  notify "Building FRIDAY. This can take a few minutes."
  (cd "$ROOT" && cargo tauri build --bundles app) || die "FRIDAY failed to build. See logs/launcher.log."
  touch "$APP"
fi

exec /usr/bin/open "$APP"
