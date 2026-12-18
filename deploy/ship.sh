#!/usr/bin/env bash
# Деплой однією командою з робочої копії (Git Bash):   bash deploy/ship.sh
# Закомічене в main → GitHub (як вийде) → сервер бота (release.sh: тести, перезапуск, відкат)
# → kino_worker.py на CT102, якщо змінився і зараз ніщо не перекодовується.
set -uo pipefail
cd "$(dirname "$0")/.."
BOT_HOST=${BOT_HOST:-root@192.168.1.198}
KINO_HOST=${KINO_HOST:-root@192.168.1.60}
KEY=${KEY:-$HOME/.ssh/proxmox_ed25519}
S="ssh -i $KEY -o BatchMode=yes -o ConnectTimeout=8"

[ "$(git rev-parse --abbrev-ref HEAD)" = main ] || { echo "✗ не на гілці main"; exit 1; }
git diff --quiet HEAD -- . ':!static/wrapped.html' || echo "! є незакомічені зміни — вони НЕ поїдуть"

echo "▸ GitHub"
git push -q 2>&1 | grep -viE 'too long|repack|commit-graph|temporary|unable to write' || true

echo "▸ сервер бота"
B=$(mktemp -u).bundle
git bundle create "$B" HEAD main 2>/dev/null || { echo "✗ git bundle"; exit 1; }
scp -q -i "$KEY" "$B" "$BOT_HOST:/tmp/vm.bundle" && scp -q -i "$KEY" deploy/release.sh "$BOT_HOST:/tmp/vm-release.sh" \
    || { echo "✗ не вдалось скопіювати на сервер"; rm -f "$B"; exit 1; }
rm -f "$B"
$S "$BOT_HOST" "FORCE=${FORCE:-} bash /tmp/vm-release.sh /tmp/vm.bundle"
RC=$?
[ "$RC" -eq 0 ] || { echo "✗ сайт/бот не викладено (код $RC) — воркер кінозалу не чіпаю"; exit "$RC"; }

# Воркер кінозалу (CT102)
here=$(cat kino_worker.py kino_fmp4.py | sha256sum | cut -c1-64)       # воркер + модуль ремонту сегментів
there=$($S "$KINO_HOST" 'cat /opt/kino/kino_worker.py /opt/kino/kino_fmp4.py | sha256sum' 2>/dev/null | cut -c1-64)
# одноразово: systemd сам ставить нову версію перед стартом і повертає стару, якщо нова падає
scp -q -i "$KEY" deploy/kino-worker-swap.sh "$KINO_HOST:/tmp/kino-worker-swap.sh"
$S "$KINO_HOST" 'install -m 755 /tmp/kino-worker-swap.sh /usr/local/sbin/kino-worker-swap.sh
    if [ ! -f /etc/systemd/system/kino-worker.service.d/swap.conf ]; then
        mkdir -p /etc/systemd/system/kino-worker.service.d
        printf "[Service]
ExecStartPre=+/usr/local/sbin/kino-worker-swap.sh
RestartSec=2
" > /etc/systemd/system/kino-worker.service.d/swap.conf
        systemctl daemon-reload; fi' || RC=1
if [ -n "$there" ] && [ "$here" != "$there" ]; then
    scp -q -i "$KEY" kino_worker.py kino_fmp4.py "$KINO_HOST:/tmp/"      # kino_fmp4.py — модуль ремонту сегментів, воркер імпортує його з /opt/kino
    $S "$KINO_HOST" 'set -e; python3 -m py_compile /tmp/kino_worker.py /tmp/kino_fmp4.py
        install -o kino -g kino -m 644 /tmp/kino_fmp4.py /opt/kino/kino_fmp4.py
        install -o kino -g kino -m 644 /tmp/kino_worker.py /opt/kino/kino_worker.py.next' || RC=1
    if [ "$($S "$KINO_HOST" 'pgrep -xc ffmpeg')" != 0 ]; then
        echo "▸ воркер кінозалу: зараз перекодовує — нову версію поставить сам, щойно звільниться"
    else
        echo "▸ воркер кінозалу"
        $S "$KINO_HOST" 'systemctl restart kino-worker; sleep 20
            if systemctl is-active --quiet kino-worker && [ ! -f /srv/kino/.worker-trial ]; then echo "✓ воркер оновлено"
            else echo "✗ воркер: нова версія не встояла — повернуто попередню"; systemctl restart kino-worker; exit 1; fi' || RC=1
    fi
fi
exit $RC
