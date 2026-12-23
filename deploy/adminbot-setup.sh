#!/usr/bin/env bash
# Бот-адмін (adminbot.py): окремий користувач, вузькі права, systemd-сервіс. Від root на сервері бота, повторно — безпечно.
# Не запускай копію з /opt/voice-monitor (туди може писати бот): скопіюй зі свого компʼютера в root-теку.
#     scp deploy/adminbot-setup.sh root@СЕРВЕР:/root/ && ssh root@СЕРВЕР bash /root/adminbot-setup.sh
# Права: читати журнали (група systemd-journal) і перезапускати рівно ці сервіси через sudo — більше нічого.
set -euo pipefail
DIR=/opt/voice-monitor
SYSTEMCTL=/usr/bin/systemctl

id adminbot &>/dev/null || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin adminbot
usermod -aG systemd-journal adminbot
# стан бота (marks.json); у юніті ще й StateDirectory= — тут на випадок запуску не через systemd
install -d -m 750 -o adminbot -g adminbot /var/lib/adminbot

if [ ! -f /etc/adminbot.env ]; then
    install -m 600 -o root -g root /dev/null /etc/adminbot.env
    cat > /etc/adminbot.env <<'EOF'
# Бот-адмін. Токен — з discord.com/developers/applications → твій застосунок → Bot → Reset Token
ADMIN_TOKEN=
# Хто може /status, /restart, /logs (Discord ID через кому). Порожньо — лише власник Discord-сервера.
ADMIN_OWNER_IDS=
# Закритий канал для журналу (бот створить сам, якщо нема)
ADMIN_CHANNEL=адмін
# Discord ID музичного бота (YTBMSC) для «10й». Порожньо — дізнаємось із першої відповіді /trap
MUSIC_BOT_ID=
EOF
fi

cat > /etc/sudoers.d/adminbot <<EOF
# бот-адмін: лише перезапуск цих сервісів
adminbot ALL=(root) NOPASSWD: $SYSTEMCTL restart voicemon, $SYSTEMCTL restart voicemon-web, $SYSTEMCTL restart musicbot, $SYSTEMCTL restart voicemon-admin
EOF
chmod 440 /etc/sudoers.d/adminbot
visudo -cf /etc/sudoers.d/adminbot >/dev/null

cat > /etc/systemd/system/voicemon-admin.service <<EOF
[Unit]
Description=Discord admin bot (server control + moderation)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=adminbot
Group=adminbot
WorkingDirectory=$DIR
EnvironmentFile=$DIR/.env
EnvironmentFile=/etc/adminbot.env
Environment=PYTHONDONTWRITEBYTECODE=1
# /var/lib/adminbot (Чорні мітки, marks.json) — systemd сам створить і віддасть користувачу adminbot
StateDirectory=adminbot
StateDirectoryMode=0750
# без токена не запускаємось (і не крутимось у перезапусках)
# без «+»: .env пише користувач voicemon, і з root-правами його змінні (LD_PRELOAD) давали б root
ExecCondition=/bin/sh -c 'test -n "\$\$ADMIN_TOKEN"'
ExecStart=$DIR/venv/bin/python adminbot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
$SYSTEMCTL daemon-reload
$SYSTEMCTL enable voicemon-admin >/dev/null 2>&1
$SYSTEMCTL restart voicemon-admin || true
if grep -q '^ADMIN_TOKEN=.' /etc/adminbot.env; then
    sleep 5; $SYSTEMCTL is-active voicemon-admin
else
    echo "Готово. Лишилось вписати токен:  nano /etc/adminbot.env   і   systemctl restart voicemon-admin"
fi
