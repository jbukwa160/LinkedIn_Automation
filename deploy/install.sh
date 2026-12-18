#!/usr/bin/env bash
# Install / remove the systemd *user* timer that runs `autopost tick` every 10 minutes.
# Each run only posts if a profile is due, so the timer itself can run as often as it likes.
#
#   deploy/install.sh             install and start
#   deploy/install.sh uninstall   stop and remove
#   deploy/install.sh status      show timer and the last runs
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UNIT_DIR="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
PY="$ROOT/.venv/bin/python"
NAME="linkedin-autopost"

case "${1:-install}" in
  install)
    if [ ! -x "$PY" ]; then
      echo "Missing $PY. Create it first:"
      echo "  cd \"$ROOT\" && python3 -m venv .venv && .venv/bin/pip install -r requirements.txt"
      exit 1
    fi
    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/$NAME.service" <<EOF
[Unit]
Description=LinkedIn autopost: publish posts that are due

[Service]
Type=oneshot
WorkingDirectory=$ROOT
ExecStart="$PY" -m autopost tick
Nice=10
TimeoutStartSec=20min
EOF
    cat > "$UNIT_DIR/$NAME.timer" <<EOF
[Unit]
Description=Run LinkedIn autopost every 10 minutes

[Timer]
OnCalendar=*:0/10
RandomizedDelaySec=90
Persistent=true

[Install]
WantedBy=timers.target
EOF
    systemctl --user daemon-reload
    systemctl --user enable --now "$NAME.timer"
    echo "Installed. The timer checks every 10 minutes; the profile schedule decides when to post."
    systemctl --user list-timers "$NAME.timer" --no-pager || true
    if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null || true)" != "yes" ]; then
      echo
      echo "Tip: 'loginctl enable-linger $USER' keeps it running while you're logged out."
    fi
    ;;
  uninstall)
    systemctl --user disable --now "$NAME.timer" 2>/dev/null || true
    rm -f "$UNIT_DIR/$NAME.service" "$UNIT_DIR/$NAME.timer"
    systemctl --user daemon-reload
    echo "Removed. Nothing will be posted automatically any more."
    ;;
  status)
    systemctl --user list-timers "$NAME.timer" --no-pager || true
    echo
    journalctl --user -u "$NAME.service" --no-pager -n 15 -o short-iso || true
    ;;
  *)
    echo "usage: $0 [install|uninstall|status]"
    exit 2
    ;;
esac
