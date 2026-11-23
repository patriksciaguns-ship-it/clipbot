#!/bin/bash
# Run ClipBot as a macOS background service (LaunchAgent): it keeps running when VS Code or the
# terminal is closed, starts by itself when you log in, and restarts itself if it crashes.
#
#   scripts/service.sh install     set it up and start it
#   scripts/service.sh stop        stop it (it starts again at the next login; use uninstall to stop that)
#   scripts/service.sh start       start it again
#   scripts/service.sh restart     stop + start (after changing code or config.yaml)
#   scripts/service.sh status      is it running?
#   scripts/service.sh uninstall   stop it and remove the service
set -euo pipefail

LABEL="com.clipbot.live"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
DOMAIN="gui/$(id -u)"

write_plist() {
  mkdir -p "$HOME/Library/LaunchAgents" "$ROOT/logs"
  cat > "$PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key>
  <array>
    <string>$ROOT/venv/bin/python</string>
    <string>$ROOT/main.py</string>
  </array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key><string>$ROOT/venv/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    <key>PYTHONUNBUFFERED</key><string>1</string>
  </dict>
  <key>RunAtLoad</key><true/>
  <!-- restart after a crash, but not after a clean stop -->
  <key>KeepAlive</key><dict><key>SuccessfulExit</key><false/></dict>
  <key>ThrottleInterval</key><integer>30</integer>
  <!-- ClipBot logs to logs/clipbot.log; this only catches crashes before logging starts -->
  <key>StandardOutPath</key><string>$ROOT/logs/service.log</string>
  <key>StandardErrorPath</key><string>$ROOT/logs/service.log</string>
</dict>
</plist>
EOF
}

running() { launchctl print "$DOMAIN/$LABEL" 2>/dev/null | grep -q "state = running"; }

case "${1:-status}" in
  install)
    write_plist
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    launchctl bootstrap "$DOMAIN" "$PLIST"
    echo "Installed and started. Dashboard: http://127.0.0.1:8000  (log: logs/clipbot.log)" ;;
  start)   launchctl kickstart "$DOMAIN/$LABEL" && echo "Started." ;;
  stop)    launchctl kill SIGTERM "$DOMAIN/$LABEL" && echo "Stopping (takes a few seconds)." ;;
  restart) launchctl kickstart -k "$DOMAIN/$LABEL" && echo "Restarted." ;;
  status)  if running; then echo "ClipBot is running."; else echo "ClipBot is NOT running."; fi ;;
  uninstall)
    launchctl bootout "$DOMAIN/$LABEL" 2>/dev/null || true
    rm -f "$PLIST"
    echo "Removed. Start it by hand with: ./venv/bin/python main.py" ;;
  *) echo "usage: $0 install|start|stop|restart|status|uninstall"; exit 1 ;;
esac
