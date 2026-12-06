#!/usr/bin/env bash
# Set up the board on a box of your own.
#
# Why: GitHub's scheduler dropped most of our runs -- the two-hourly scan
# fired three times in a day, the daily log refresh never fired at all, and
# the watcher never fired either. Nothing was being measured. A $5 box runs
# all of it on a cron that actually works, and the watcher runs continuously
# instead of in fifty-minute bursts.
#
# Tested against Ubuntu 22.04/24.04. Run as root on a fresh box:
#   bash install.sh
set -euo pipefail

REPO_SSH="git@github.com:walkdownj5/board.git"
DIR="/opt/board"
USER_NAME="board"

say() { printf '\n=== %s\n' "$1"; }

say "packages"
apt-get update -qq
apt-get install -y -qq git python3 python3-venv ca-certificates

say "user"
id -u "$USER_NAME" >/dev/null 2>&1 || useradd -r -m -d /home/"$USER_NAME" -s /bin/bash "$USER_NAME"

say "ssh key for GitHub"
SSH_DIR="/home/$USER_NAME/.ssh"
mkdir -p "$SSH_DIR"
if [ ! -f "$SSH_DIR/id_ed25519" ]; then
  sudo -u "$USER_NAME" ssh-keygen -t ed25519 -N "" -f "$SSH_DIR/id_ed25519" -C "board@$(hostname)"
fi
ssh-keyscan -t ed25519 github.com > "$SSH_DIR/known_hosts" 2>/dev/null
chown -R "$USER_NAME:$USER_NAME" "$SSH_DIR"
chmod 700 "$SSH_DIR"; chmod 600 "$SSH_DIR"/id_ed25519

echo
echo "-------------------------------------------------------------"
echo "ADD THIS AS A DEPLOY KEY WITH WRITE ACCESS, THEN RE-RUN:"
echo "  github.com/walkdownj5/board  ->  Settings  ->  Deploy keys"
echo "  ->  Add deploy key  ->  tick 'Allow write access'"
echo
cat "$SSH_DIR/id_ed25519.pub"
echo "-------------------------------------------------------------"
echo

if ! sudo -u "$USER_NAME" ssh -o StrictHostKeyChecking=yes -T git@github.com 2>&1 | grep -q "successfully authenticated"; then
  echo "GitHub is not accepting that key yet. Add it above, then run this again."
  exit 1
fi

say "clone"
if [ -d "$DIR/.git" ]; then
  sudo -u "$USER_NAME" git -C "$DIR" fetch --depth=20 origin main -q
  sudo -u "$USER_NAME" git -C "$DIR" reset --hard origin/main -q
else
  mkdir -p "$DIR"; chown "$USER_NAME:$USER_NAME" "$DIR"
  sudo -u "$USER_NAME" git clone --depth 20 "$REPO_SSH" "$DIR"
fi
sudo -u "$USER_NAME" git -C "$DIR" config user.name  "board"
sudo -u "$USER_NAME" git -C "$DIR" config user.email "board@users.noreply.github.com"

say "secrets"
ENVF="/etc/board.env"
if [ ! -f "$ENVF" ]; then
  cat > "$ENVF" <<'ENVEOF'
# Your SportsGameOdds key. Required.
SGO_KEY=
# A long random ntfy topic for phone pushes. Optional but recommended.
NTFY_TOPIC=
# A Discord or Slack incoming webhook. Optional.
WEBHOOK_URL=
ENVEOF
  chmod 600 "$ENVF"
  echo "Created $ENVF -- put your key in it, then re-run."
  exit 1
fi
grep -q '^SGO_KEY=.\+' "$ENVF" || { echo "SGO_KEY is empty in $ENVF"; exit 1; }

say "services"
install -m 644 "$DIR/deploy/board-watch.service" /etc/systemd/system/
for u in board-scan board-logs board-sync; do
  install -m 644 "$DIR/deploy/$u.service" /etc/systemd/system/
  install -m 644 "$DIR/deploy/$u.timer"   /etc/systemd/system/
done
systemctl daemon-reload
systemctl enable --now board-watch.service
systemctl enable --now board-scan.timer board-logs.timer board-sync.timer

say "done"
systemctl --no-pager --lines=0 status board-watch.service || true
echo
echo "Watch it work:   journalctl -u board-watch -f"
echo "Timers:          systemctl list-timers 'board-*'"
