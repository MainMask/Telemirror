#!/usr/bin/env bash
# One-time systemd setup for telemirror on a VPS. Idempotent.
# Units are installed as root-owned copies, not symlinks into the repo: the
# repo belongs to the telemirror user, and a unit it could edit would run
# whatever it says. After a unit changes in the repo, re-run this script.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
APP_USER=telemirror
UNITS=(
    telemirror@.service
    telemirror-past@.service
    telemirror-task@.service
    telemirror-alert@.service
    telemirror-autostart.service
    telemirror-restart.service
    telemirror-restart.timer
    telemirror-health.service
    telemirror-health.timer
    telemirror-report.service
    telemirror-report.timer
    telemirror-backup.service
    telemirror-backup.timer
    telemirror-panel.service
)
TIMERS=(telemirror-health.timer telemirror-restart.timer telemirror-report.timer)
AUTOSTART="$REPO_DIR/projects/autostart.list"

if [ "$(id -u)" -ne 0 ]; then
    echo "Root required: sudo $0" >&2
    exit 1
fi
# The units' paths are fixed (WorkingDirectory=, ExecStart=, the autostart list).
if [ "$REPO_DIR" != /opt/telemirror ]; then
    echo "The repo must be at /opt/telemirror (it's at $REPO_DIR) — see deploy/README.md" >&2
    exit 1
fi

echo "== 1/7 user $APP_USER =="
if ! id -u "$APP_USER" >/dev/null 2>&1; then
    useradd --system --home-dir "/var/lib/$APP_USER" --create-home --shell /usr/sbin/nologin "$APP_USER"
    echo "  created"
fi
chown -R "$APP_USER:$APP_USER" "$REPO_DIR"
chmod 750 "$REPO_DIR"
echo "  $REPO_DIR owned by $APP_USER"

echo
echo "== 2/7 swap =="
"$REPO_DIR/deploy/setup-swap.sh"

echo
echo "== 3/7 systemd units =="
# Turned on the old way (systemctl enable): move them to the panel's boot list.
install -d -o "$APP_USER" -g "$APP_USER" "$REPO_DIR/projects"
migrated=()
for link in /etc/systemd/system/*.wants/telemirror@*.service /etc/systemd/system/*.wants/telemirror-*.timer; do
    [ -L "$link" ] || continue
    unit="$(basename "$link")"
    migrated+=("$unit")
    systemctl disable "$unit" >/dev/null 2>&1 || rm -f "$link"
    echo "  $unit: from systemctl enable to $AUTOSTART"
done
if [ ! -e "$AUTOSTART" ] && [ ${#migrated[@]} -eq 0 ]; then
    migrated=("${TIMERS[@]}")  # first install: the timers on, as before
fi
if [ ${#migrated[@]} -gt 0 ]; then
    { [ -e "$AUTOSTART" ] && cat "$AUTOSTART"; printf '%s\n' "${migrated[@]}"; } | sort -u > "$AUTOSTART.new"
    install -m 644 -o "$APP_USER" -g "$APP_USER" "$AUTOSTART.new" "$AUTOSTART"
    rm -f "$AUTOSTART.new"
fi
for unit in "${UNITS[@]}"; do
    rm -f "/etc/systemd/system/$unit"  # an old symlink into the repo
    install -m 644 -o root -g root "$REPO_DIR/deploy/systemd/$unit" "/etc/systemd/system/$unit"
    echo "  /etc/systemd/system/$unit"
done
# Units no longer in the repo (pre-project ones): drop what's left of them.
for unit in telemirror.service telemirror-past-courses.service telemirror-past-live.service; do
    link="/etc/systemd/system/$unit"
    if [ -L "$link" ] && [ ! -e "$link" ]; then
        rm -f "$link"
        echo "  removed the dangling $link"
    fi
done

echo
echo "== 4/7 polkit: the panel may start/stop/restart our units =="
install -m 644 -o root -g root "$REPO_DIR/deploy/polkit/50-telemirror.rules" /etc/polkit-1/rules.d/50-telemirror.rules
echo "  /etc/polkit-1/rules.d/50-telemirror.rules"

echo
echo "== 5/7 journal limit =="
install -d /etc/systemd/journald.conf.d
install -m 644 -o root -g root \
    "$REPO_DIR/deploy/systemd/journald.conf.d/telemirror.conf" \
    /etc/systemd/journald.conf.d/telemirror.conf
echo "  /etc/systemd/journald.conf.d/telemirror.conf"
# Persistent journal: without /var/log/journal, journald writes to tmpfs and
# SystemMaxUse is ignored.
install -d -g systemd-journal -m 2755 /var/log/journal
systemctl restart systemd-journald

echo
echo "== 6/7 /tmp cleanup cron =="
install -m 644 -o root -g root \
    "$REPO_DIR/deploy/cron.d/telemirror-tmp" /etc/cron.d/telemirror-tmp
echo "  /etc/cron.d/telemirror-tmp"

echo
echo "== 7/7 daemon-reload + boot list =="
systemctl daemon-reload
systemctl enable telemirror-autostart.service
# The backup: always on, not one of the panel's switches (as Teleharvester's)
systemctl enable --now telemirror-backup.timer
echo "  telemirror-backup.timer enabled and started"
# Only the timers now: the mirrors on the list start once the panel or a reboot starts them.
for timer in "${TIMERS[@]}"; do
    if grep -qxF "$timer" "$AUTOSTART" 2>/dev/null; then
        systemctl start "$timer"
        echo "  $timer started"
    fi
done

cat <<'EOF'

Done. Units are installed; no mirror was started. Next, by hand:

  # the Telegram control panel (needs PANEL_BOT_TOKEN + PANEL_ADMIN_IDS in .env):
  systemctl enable --now telemirror-panel.service
  journalctl -u telemirror-panel.service -f

  # then in the bot: 📁 Проекты → ➕ Новый проект → … → ▶️ Запустить
  # (coming from telemirror.service: python -m telemirror.projects migrate — deploy/README.md)

  # then check the whole installation (or ⚙️ Настройки → 🧾 Диагностика сервера):
  sudo -u telemirror .venv/bin/python -m telemirror.selfcheck

Details — deploy/README.md
EOF
