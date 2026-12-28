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
# Теки з випадковим іменем: у /tmp із відомими назвами інший користувач сервера міг би підсунути свій файл,
# який ми потім запустили б від root.
L=$(mktemp -d) || exit 1
BOT_TMP=
KINO_TMP=
cleanup() {
    rm -rf "$L"
    [ -z "$BOT_TMP" ] || $S "$BOT_HOST" "rm -rf '$BOT_TMP'"
    [ -z "$KINO_TMP" ] || $S "$KINO_HOST" "rm -rf '$KINO_TMP'"
}
trap cleanup EXIT
git bundle create "$L/vm.bundle" HEAD main 2>/dev/null || { echo "✗ git bundle"; exit 1; }
# root-копії — саме закомічене, не робоча тека
git show HEAD:watchdog.py > "$L/watchdog.py" && git show HEAD:deploy/release.sh > "$L/release.sh" \
    && git show HEAD:deploy/auto-release.sh > "$L/auto-release.sh" || { echo "✗ git show"; exit 1; }
BOT_TMP=$($S "$BOT_HOST" 'd=$(mktemp -d /tmp/vm-ship.XXXXXX) && chmod 755 "$d" && echo "$d"')
[ -n "$BOT_TMP" ] && scp -q -i "$KEY" "$L"/* "$BOT_HOST:$BOT_TMP/" && $S "$BOT_HOST" "chmod 644 '$BOT_TMP'/*" \
    || { echo "✗ не вдалось скопіювати на сервер"; exit 1; }
$S "$BOT_HOST" "FORCE=${FORCE:-} bash '$BOT_TMP/release.sh' '$BOT_TMP/vm.bundle'"
RC=$?
[ "$RC" -eq 0 ] || { echo "✗ сайт/бот не викладено (код $RC) — воркер кінозалу не чіпаю"; exit "$RC"; }

# Root-скрипти живуть окремо від /opt (туди може писати бот) і оновлюються лише звідси, з компʼютера власника.
$S "$BOT_HOST" "set -e; cd '$BOT_TMP'; python3 -I -c 'import ast; ast.parse(open(\"watchdog.py\", encoding=\"utf-8\").read())'
    bash -n release.sh; bash -n auto-release.sh
    install -d -o root -g root -m 755 /usr/local/libexec/voicemon
    install -o root -g root -m 755 release.sh auto-release.sh /usr/local/libexec/voicemon/
    install -o root -g root -m 644 watchdog.py /usr/local/libexec/voicemon/watchdog.py" \
    || { echo "✗ не вдалося оновити root-копії в /usr/local/libexec/voicemon"; RC=1; }

# Воркер кінозалу (CT102) — теж саме закомічене: порівнюємо й шлемо копії з HEAD, не з робочої теки
git show HEAD:kino_worker.py > "$L/kino_worker.py" && git show HEAD:kino_fmp4.py > "$L/kino_fmp4.py" \
    && git show HEAD:deploy/kino-worker-swap.sh > "$L/kino-worker-swap.sh" || { echo "✗ git show"; exit 1; }
here=$(cat "$L/kino_worker.py" "$L/kino_fmp4.py" | sha256sum | cut -c1-64)       # воркер + модуль ремонту сегментів
there=$($S "$KINO_HOST" 'cat /opt/kino/kino_worker.py /opt/kino/kino_fmp4.py | sha256sum' 2>/dev/null | cut -c1-64)
# одноразово: systemd сам ставить нову версію перед стартом і повертає стару, якщо нова падає
KINO_TMP=$($S "$KINO_HOST" 'mktemp -d /tmp/vm-ship.XXXXXX')
[ -n "$KINO_TMP" ] && scp -q -i "$KEY" "$L/kino-worker-swap.sh" "$L/kino_worker.py" "$L/kino_fmp4.py" "$KINO_HOST:$KINO_TMP/" \
    || { echo "✗ не вдалось скопіювати на CT102"; exit 1; }
$S "$KINO_HOST" "install -m 755 '$KINO_TMP/kino-worker-swap.sh' /usr/local/sbin/kino-worker-swap.sh" || exit 1
$S "$KINO_HOST" '
    if [ ! -f /etc/systemd/system/kino-worker.service.d/swap.conf ]; then
        mkdir -p /etc/systemd/system/kino-worker.service.d
        printf "[Service]
ExecStartPre=+/usr/local/sbin/kino-worker-swap.sh
RestartSec=2
" > /etc/systemd/system/kino-worker.service.d/swap.conf
        systemctl daemon-reload; fi' || RC=1
if [ -n "$there" ] && [ "$here" != "$there" ]; then
    # kino_fmp4.py — модуль ремонту сегментів, воркер імпортує його з /opt/kino
    $S "$KINO_HOST" "set -e; cd '$KINO_TMP'; python3 -m py_compile kino_worker.py kino_fmp4.py
        install -o kino -g kino -m 644 kino_fmp4.py /opt/kino/kino_fmp4.py
        install -o kino -g kino -m 644 kino_worker.py /opt/kino/kino_worker.py.next" || RC=1
    # зайнятий = працює ffmpeg або в теці на SSD лежить файл: фільм готується чи переноситься на жорсткий диск
    if [ "$($S "$KINO_HOST" 'pgrep -x ffmpeg >/dev/null || ls -A /srv/ssd/stage 2>/dev/null | grep -q . && echo 1 || echo 0')" != 0 ]; then
        echo "▸ воркер кінозалу: зараз готує фільм — нову версію поставить сам, щойно звільниться"
    else
        echo "▸ воркер кінозалу"
        # Позначку пробного запуску воркер знімає за 15 с ПІСЛЯ стартового обходу бібліотеки, а той буває довгим —
        # тому чекаємо на неї до 90 с. Хеш: після падіння swap-скрипт повертає стару версію й теж знімає позначку.
        $S "$KINO_HOST" "systemctl restart kino-worker
            for i in \$(seq 45); do sleep 2; [ -f /srv/kino/.worker-trial ] || break; done
            sleep 3
            if systemctl is-active --quiet kino-worker && [ ! -f /srv/kino/.worker-trial ] \
                && [ \"\$(cat /opt/kino/kino_worker.py /opt/kino/kino_fmp4.py | sha256sum | cut -c1-64)\" = '$here' ]; then echo '✓ воркер оновлено'
            else echo '✗ воркер: нова версія не встояла — повернуто попередню'; systemctl restart kino-worker; exit 1; fi" || RC=1
    fi
fi
exit $RC
