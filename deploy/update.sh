#!/usr/bin/env bash
# Оновлення: bash update.sh [джерело]  (за замовчуванням — origin)
set -euo pipefail
cd /opt/voice-monitor
sudo -u voicemon git pull -q --ff-only ${1:+"$1"} ${1:+main}
sudo -u voicemon venv/bin/pip install -q -U -r requirements.txt
systemctl restart voicemon
if systemctl is-enabled --quiet voicemon-web 2>/dev/null; then systemctl restart voicemon-web; fi
