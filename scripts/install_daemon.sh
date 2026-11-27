#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

PLIST_TEMPLATE="$SCRIPT_DIR/com.pixie.daemon.plist"
LAUNCH_AGENTS_DIR="$HOME/Library/LaunchAgents"
PLIST_DEST="$LAUNCH_AGENTS_DIR/com.pixie.daemon.plist"
LOG_DIR="$HOME/Library/Logs"
LOG_FILE="$LOG_DIR/pixie-daemon.log"

if [[ ! -x "$REPO_ROOT/.venv/bin/python" ]]; then
    echo "Error: Python virtualenv not found at $REPO_ROOT/.venv/bin/python" >&2
    exit 1
fi

if [[ ! -f "$PLIST_TEMPLATE" ]]; then
    echo "Error: Plist template not found at $PLIST_TEMPLATE" >&2
    exit 1
fi

# Resolve PIXIE_HOST (env overrides .env, default 127.0.0.1)
RESOLVED_HOST="${PIXIE_HOST:-}"
if [[ -z "$RESOLVED_HOST" && -f "$REPO_ROOT/.env" ]]; then
    ENV_HOST="$(grep -E '^PIXIE_HOST=' "$REPO_ROOT/.env" | tail -n 1 | cut -d '=' -f 2- | tr -d '"' | tr -d "'" | xargs || true)"
    if [[ -n "$ENV_HOST" ]]; then
        RESOLVED_HOST="$ENV_HOST"
    fi
fi
RESOLVED_HOST="${RESOLVED_HOST:-127.0.0.1}"

RESOLVED_PORT="${PIXIE_PORT:-8000}"

mkdir -p "$LAUNCH_AGENTS_DIR" "$LOG_DIR"

sed \
    -e "s|__PIXIE_ROOT__|$REPO_ROOT|g" \
    -e "s|__PIXIE_HOST__|$RESOLVED_HOST|g" \
    -e "s|__PIXIE_PORT__|$RESOLVED_PORT|g" \
    -e "s|__PIXIE_LOG__|$LOG_FILE|g" \
    "$PLIST_TEMPLATE" > "$PLIST_DEST"

chmod 644 "$PLIST_DEST"
plutil -lint "$PLIST_DEST" >/dev/null

UID_NUM="$(id -u)"
DOMAIN="gui/$UID_NUM"
SERVICE="$DOMAIN/com.pixie.daemon"

# Unload any stale registration before bootstrapping
launchctl bootout "$SERVICE" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$PLIST_DEST"
launchctl kickstart -k "$SERVICE"

CHECK_HOST="$RESOLVED_HOST"
if [[ "$CHECK_HOST" == "0.0.0.0" || "$CHECK_HOST" == "::" ]]; then
    CHECK_HOST="127.0.0.1"
fi

HEALTH_URL="http://${CHECK_HOST}:${RESOLVED_PORT}/health"
echo "Waiting for P.I.X.I.E. daemon at $HEALTH_URL ..."

for _ in {1..20}; do
    if curl -fsS "$HEALTH_URL" >/dev/null 2>&1; then
        echo "P.I.X.I.E. daemon installed and healthy at $HEALTH_URL"
        echo "Logs: $LOG_FILE"
        exit 0
    fi
    sleep 0.5
done

echo "Error: Daemon loaded but failed health check at $HEALTH_URL. Check $LOG_FILE" >&2
exit 1
