#!/bin/sh
# Serve the local copy of the site as a LaunchAgent, on http://127.0.0.1:8767,
# for review. It starts at login and is restarted if it exits; re-running
# this stops and starts it again. It needs neither the node, the scan nor
# the peer helper, and touches none of them.
#
# The tracker is not a LaunchAgent: it is run by hand, now and then, with
# update.sh. An always-on tracker job left by an earlier version of this
# script is stopped and removed.
set -eu
DIR="$(cd "$(dirname "$0")" && pwd)"
TRACKER="local.sleeping-coins-tracker"
SITE="local.sleeping-coins-site"
DOMAIN="gui/$(id -u)"
PORT="${PORT:-8767}"
PYTHON="${PYTHON:-$(command -v python3)}"

mkdir -p "$DIR/data/logs" "$DIR/data" "$HOME/Library/LaunchAgents"
if [ ! -f "$DIR/data/starting.sqlite" ]; then
  echo "data/starting.sqlite is missing: run python3 starting_data.py first" >&2
  exit 1
fi
if [ ! -f "$DIR/site/index.html" ]; then
  echo "site/ is missing: run python3 build_site.py first" >&2
  exit 1
fi

plist() {  # label, command..., then the rest of the job on stdin
  label="$1"
  shift
  {
    cat <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$label</string>
  <key>ProgramArguments</key><array>
EOF
    for word in "$@"; do echo "    <string>$word</string>"; done
    cat <<EOF
  </array>
  <key>EnvironmentVariables</key><dict>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
EOF
    cat
    cat <<EOF
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>ThrottleInterval</key><integer>30</integer>
</dict>
</plist>
EOF
  } > "$HOME/Library/LaunchAgents/$label.plist"
}

plist "$SITE" "$PYTHON" -m http.server "$PORT" --bind 127.0.0.1 --directory "$DIR/site" <<EOF
  <key>WorkingDirectory</key><string>$DIR</string>
  <key>ProcessType</key><string>Background</string>
  <key>StandardOutPath</key><string>$DIR/data/logs/site.log</string>
  <key>StandardErrorPath</key><string>$DIR/data/logs/site.log</string>
EOF

launchctl bootout "$DOMAIN/$TRACKER" 2>/dev/null || true          # the always-on tracker of an earlier version
rm -f "$HOME/Library/LaunchAgents/$TRACKER.plist"
launchctl bootout "$DOMAIN/$SITE" 2>/dev/null || true
launchctl bootstrap "$DOMAIN" "$HOME/Library/LaunchAgents/$SITE.plist"
echo "installed: the site's local copy ($SITE) at http://127.0.0.1:$PORT; its log in $DIR/data/logs/"
echo "to stop and remove: launchctl bootout $DOMAIN/$SITE"
