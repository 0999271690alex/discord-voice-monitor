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

# Воркер кінозалу (CT102)
here=$(sha256sum kino_worker.py | cut -c1-64)
there=$($S "$KINO_HOST" 'sha256sum /opt/kino/kino_worker.py' 2>/dev/null | cut -c1-64)
if [ -n "$there" ] && [ "$here" != "$there" ]; then
    if [ "$($S "$KINO_HOST" 'pgrep -c ffmpeg')" != 0 ]; then
        echo "! kino_worker.py змінився, але зараз іде перекодування — запусти ship.sh пізніше"
    else
        echo "▸ воркер кінозалу"
        scp -q -i "$KEY" kino_worker.py "$KINO_HOST:/tmp/kino_worker.py"
        $S "$KINO_HOST" 'set -e; cp /opt/kino/kino_worker.py /opt/kino/kino_worker.py.prev
            python3 -m py_compile /tmp/kino_worker.py
            install -o kino -g kino -m 644 /tmp/kino_worker.py /opt/kino/kino_worker.py
            systemctl restart kino-worker; sleep 3
            if systemctl is-active --quiet kino-worker; then echo "✓ воркер оновлено"
            else install -o kino -g kino -m 644 /opt/kino/kino_worker.py.prev /opt/kino/kino_worker.py
                 systemctl restart kino-worker; echo "✗ воркер не піднявся — повернув попередній"; exit 1; fi' || RC=1
    fi
fi
exit $RC
