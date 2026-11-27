#!/usr/bin/env bash
set -euo pipefail

PLIST_DEST="$HOME/Library/LaunchAgents/com.pixie.daemon.plist"
UID_NUM="$(id -u)"
SERVICE="gui/$UID_NUM/com.pixie.daemon"

if launchctl print "$SERVICE" >/dev/null 2>&1; then
    launchctl bootout "$SERVICE" || true
    echo "Stopped and unloaded com.pixie.daemon."
else
    launchctl bootout "$SERVICE" 2>/dev/null || true
fi

if [[ -f "$PLIST_DEST" ]]; then
    rm -f "$PLIST_DEST"
    echo "Removed $PLIST_DEST."
else
    echo "No LaunchAgent plist present at $PLIST_DEST."
fi

echo "P.I.X.I.E. background daemon uninstalled."
