#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
WORKER_SCRIPT="$SCRIPT_DIR/device_worker.py"

print_termux_instructions() {
    cat <<'EOF'
=== Android Termux Setup (Galaxy S24 / S23 Ultra) ===
1. Install Termux (from F-Droid / GitHub) and grant storage permission:
     pkg update && pkg install -y python
     pip install websockets
     termux-setup-storage

2. Copy scripts/device_worker.py onto your phone (e.g. ~/device_worker.py).

3. Configure environment variables (use s24 or s23u as PIXIE_DEVICE_ID):
     export PIXIE_CLOUD_URL="wss://your-pixie-host.example.com"
     export PIXIE_DEVICE_ID="s24"
     export PIXIE_API_TOKEN="your-pixie-api-token"
     export PIXIE_DEVICE_ROOT="/storage/emulated/0"

4. Run in background with wake lock:
     termux-wake-lock
     python ~/device_worker.py
   (Optional: add the launch command to ~/.termux/boot/start-pixie-worker.sh with Termux:Boot)
EOF
}

if [[ "${1:-}" == "--termux" ]]; then
    print_termux_instructions
    exit 0
fi

OS_NAME="$(uname -s)"
if [[ "$OS_NAME" != "Darwin" ]]; then
    echo "Non-macOS environment detected ($OS_NAME)."
    print_termux_instructions
    exit 0
fi

if [[ ! -f "$WORKER_SCRIPT" ]]; then
    echo "Error: Worker script not found at $WORKER_SCRIPT" >&2
    exit 1
fi

LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_DEST="$LAUNCH_AGENTS_DIR/com.pixie.device-worker.plist"
LOG_DIR="$HOME/Library/Logs"
LOG_FILE="$LOG_DIR/pixie-device-worker.log"
UID_NUM="$(id -u)"
DOMAIN="gui/$UID_NUM"
SERVICE="$DOMAIN/com.pixie.device-worker"

if [[ "${1:-}" == "--uninstall" ]]; then
    launchctl bootout "$SERVICE" 2>/dev/null || true
    rm -f "$PLIST_DEST"
    echo "Uninstalled P.I.X.I.E. device worker LaunchAgent ($PLIST_DEST)."
    exit 0
fi

PYTHON_BIN="${PIXIE_WORKER_PYTHON:-$REPO_ROOT/.venv/bin/python}"
if [[ ! -x "$PYTHON_BIN" ]]; then
    PYTHON_BIN="$(command -v python3 || true)"
fi
if [[ -z "$PYTHON_BIN" || ! -x "$PYTHON_BIN" ]]; then
    echo "Error: No executable Python interpreter found." >&2
    exit 1
fi

read_env_var() {
    local key="$1"
    local val="${!key:-}"
    if [[ -z "$val" && -f "$REPO_ROOT/.env" ]]; then
        val="$(grep -E "^${key}=" "$REPO_ROOT/.env" | tail -n 1 | cut -d '=' -f 2- | tr -d '"' | tr -d "'" | xargs || true)"
    fi
    printf '%s' "$val"
}

RESOLVED_CLOUD_URL="$(read_env_var PIXIE_CLOUD_URL)"
RESOLVED_CLOUD_URL="${RESOLVED_CLOUD_URL:-ws://127.0.0.1:8000}"
RESOLVED_DEVICE_ID="$(read_env_var PIXIE_DEVICE_ID)"
RESOLVED_DEVICE_ID="${RESOLVED_DEVICE_ID:-mac}"
RESOLVED_API_TOKEN="$(read_env_var PIXIE_API_TOKEN)"
RESOLVED_DEVICE_ROOT="$(read_env_var PIXIE_DEVICE_ROOT)"
RESOLVED_DEVICE_ROOT="${RESOLVED_DEVICE_ROOT:-$HOME/Documents}"

mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR"

xml_escape() {
    local s="$1"
    s="${s//&/&amp;}"
    s="${s//</&lt;}"
    s="${s//>/&gt;}"
    printf '%s' "$s"
}

cat >"$PLIST_DEST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>com.pixie.device-worker</string>

    <key>WorkingDirectory</key>
    <string>$(xml_escape "$REPO_ROOT")</string>

    <key>ProgramArguments</key>
    <array>
        <string>$(xml_escape "$PYTHON_BIN")</string>
        <string>$(xml_escape "$WORKER_SCRIPT")</string>
        <string>--device-id</string>
        <string>$(xml_escape "$RESOLVED_DEVICE_ID")</string>
    </array>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
        <key>PIXIE_CLOUD_URL</key>
        <string>$(xml_escape "$RESOLVED_CLOUD_URL")</string>
        <key>PIXIE_DEVICE_ID</key>
        <string>$(xml_escape "$RESOLVED_DEVICE_ID")</string>
        <key>PIXIE_API_TOKEN</key>
        <string>$(xml_escape "$RESOLVED_API_TOKEN")</string>
        <key>PIXIE_DEVICE_ROOT</key>
        <string>$(xml_escape "$RESOLVED_DEVICE_ROOT")</string>
    </dict>

    <key>ProcessType</key>
    <string>Background</string>

    <key>LowPriorityIO</key>
    <true/>

    <key>RunAtLoad</key>
    <true/>

    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>

    <key>ThrottleInterval</key>
    <integer>5</integer>

    <key>StandardOutPath</key>
    <string>$(xml_escape "$LOG_FILE")</string>

    <key>StandardErrorPath</key>
    <string>$(xml_escape "$LOG_FILE")</string>
</dict>
</plist>
EOF

chmod 600 "$PLIST_DEST"
plutil -lint "$PLIST_DEST" >/dev/null

if [[ "${1:-}" == "--dry-run" ]]; then
    echo "Generated valid plist at $PLIST_DEST (dry-run; not loaded)."
    print_termux_instructions
    exit 0
fi

launchctl bootout "$SERVICE" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST_DEST"
launchctl kickstart -k "$SERVICE"

echo "P.I.X.I.E. device worker LaunchAgent installed and started ($SERVICE)."
echo "Logs: $LOG_FILE"
echo ""
print_termux_instructions
