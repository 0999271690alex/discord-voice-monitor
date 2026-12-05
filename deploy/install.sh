#!/usr/bin/env bash
# Встановлення в Debian 12 (LXC), від root:  bash install.sh <git-репозиторій або шлях до bundle>
set -euo pipefail
SRC="${1:?вкажи джерело: URL репозиторію або файл .bundle}"
DIR=/opt/voice-monitor

apt-get update -qq
apt-get install -y -qq python3 python3-venv git ca-certificates sudo >/dev/null

id voicemon &>/dev/null || useradd --system --home "$DIR" --shell /usr/sbin/nologin voicemon
if [ ! -d "$DIR/.git" ]; then
    install -d -o voicemon -g voicemon "$DIR"
    sudo -u voicemon git clone -q "$SRC" "$DIR"
fi
sudo -u voicemon python3 -m venv "$DIR/venv"
sudo -u voicemon "$DIR/venv/bin/pip" install -q -U pip -r "$DIR/requirements.txt"

if [ ! -f "$DIR/.env" ]; then
    install -m 600 -o voicemon -g voicemon "$DIR/.env.example" "$DIR/.env"
fi
cp "$DIR/voicemon.service" /etc/systemd/system/voicemon.service
systemctl daemon-reload
systemctl enable voicemon >/dev/null
echo "Готово. Впиши токен:  nano $DIR/.env   і запусти:  systemctl start voicemon"
