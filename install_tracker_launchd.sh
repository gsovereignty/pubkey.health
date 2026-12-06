#!/bin/sh
# Run the tracker all the time, as a LaunchAgent. It watches every output
# believed unspent on six lines to public Electrum servers, records each
# spend the moment it shows in the mempool (its first-seen time, much closer
# to when it was sent than its block's time) and again when it confirms,
# and keeps site/ rebuilt. It starts at login and is restarted if it exits;
# re-running this stops and starts it again. It does not publish: update.sh
# does, and while this runs update.sh only publishes site/ as it is kept.
# It needs neither the node, the scan nor the peer helper.
#
#     launchctl bootout gui/$(id -u)/local.sleeping-coins-tracker    # stop it, until this is run again
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
TRACKER="local.sleeping-coins-tracker"
DOMAIN="gui/$(id -u)"
PYTHON="${PYTHON:-$(command -v python3)}"
AGENT="$HOME/Library/LaunchAgents/$TRACKER.plist"

mkdir -p "$DIR/data/logs" "$HOME/Library/LaunchAgents"
if [ ! -f "$DIR/data/starting.sqlite" ]; then
  echo "data/starting.sqlite is missing: run python3 starting_data.py first" >&2
  exit 1
fi
if pgrep -f "tracker.py --once" >/dev/null 2>&1; then
  echo "an update (tracker.py --once) is running: wait for it to finish first" >&2
  exit 1
fi

cat > "$AGENT" <<PLIST
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$TRACKER</string>
  <key>ProgramArguments</key><array>
    <string>$PYTHON</string>
    <string>$DIR/tracker.py</string>
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$DIR/data/logs/tracker.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/logs/tracker.log</string>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
</dict>
</plist>
PLIST

launchctl bootout "$DOMAIN/$TRACKER" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$AGENT"
echo "installed: the tracker ($TRACKER), always on; its log in $DIR/data/logs/tracker.log"
echo "to stop it: launchctl bootout $DOMAIN/$TRACKER"
