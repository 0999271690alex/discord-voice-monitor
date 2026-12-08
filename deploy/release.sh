#!/usr/bin/env bash
# Викласти нову версію з перевіркою і відкатом. Від root на сервері бота:
#     bash release.sh /tmp/vm.bundle        (FORCE=1 — не чекати, поки хтось вибирає реліз у Discord)
# Кроки: чекаємо, поки ніхто не посеред вибору → pull → компіляція → тести на копії бази →
# перезапуск → перевірка сайту й бота. Якщо щось не так — повертаємо попередню версію.
set -uo pipefail
SRC="${1:?вкажи bundle або git-джерело}"
DIR=/opt/voice-monitor
cd "$DIR"
G() { sudo -u voicemon git "$@"; }
PY="$DIR/venv/bin/python"
WEB_ONLY='^(web|kinoweb|kinonew|kinofun|kinoguide|bdayweb|gamelinks|adminbot)\.py$|^static/|^tests/|^deploy/|^tvapp/|\.md$|^kino_worker\.py$'

say() { echo "▸ $*"; }
die() { echo "✗ $*"; exit 1; }

busy() {
    "$PY" - <<'EOF'
import sqlite3
c = sqlite3.connect("file:data/voice.db?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*) FROM kino_items WHERE state IN ('meta','choosing')").fetchone()[0])
EOF
}

# 1. Ніхто не посеред вибору релізу в Discord (перезапуск бота зламав би кнопки)
if [ -z "${FORCE:-}" ]; then
    for i in $(seq 1 30); do
        n=$(busy) || n=0
        [ "$n" = 0 ] && break
        [ "$i" = 1 ] && say "хтось вибирає реліз у Discord ($n) — чекаю до 5 хв…"
        sleep 10
    done
    [ "$n" = 0 ] || die "досі хтось вибирає реліз — спробуй пізніше або FORCE=1"
fi

OLD=$(G rev-parse HEAD)
G pull -q --ff-only "$SRC" main || die "git pull не вдався"
NEW=$(G rev-parse HEAD)
if [ "$OLD" = "$NEW" ]; then say "нічого нового ($(G log -1 --format='%h %s'))"; exit 0; fi
CHANGED=$(G diff --name-only "$OLD" "$NEW")
say "оновлення $(echo "$OLD" | cut -c1-7) → $(echo "$NEW" | cut -c1-7):"
G log --format='    %h %s' "$OLD..$NEW"

rollback() {
    echo "✗ $1 — повертаю попередню версію $(echo "$OLD" | cut -c1-7)"
    G reset -q --hard "$OLD"
    if [ "${RESTARTED:-}" ]; then
        systemctl restart voicemon-web voicemon
        sleep 3
        curl -sf http://127.0.0.1:8080/healthz >/dev/null && echo "  стара версія працює" || echo "  !!! і стара версія не піднялась — дивись journalctl -u voicemon-web"
    fi
    exit 1
}

# 2. Залежності, якщо змінились
if echo "$CHANGED" | grep -qx requirements.txt; then
    say "встановлюю залежності"
    sudo -u voicemon "$DIR/venv/bin/pip" install -q -r requirements.txt || rollback "pip install"
fi

# 3. Компіляція всіх .py
say "компіляція"
ERR=$(sudo -u voicemon "$PY" -m py_compile ./*.py 2>&1) || { echo "$ERR" | tail -6; rollback "синтаксична помилка"; }

# 4. Тести на копії бази
if [ -f tests/smoke.py ]; then
    say "тести на копії бази"
    OUT=$(sudo -u voicemon env $(grep -v '^#' .env | xargs) "$PY" tests/smoke.py 2>&1 | grep -iv deprecat)
    RC=${PIPESTATUS[0]}
    echo "$OUT" | grep -E '✓|✗|^  -|Повільно|^ +[0-9]{3} ' | grep -vE '^ +200 ' | sed 's/^/    /'
    echo "$OUT" | grep -q '✓ усе гаразд' || rollback "тести не пройшли"
fi

# 5. Перезапуск: сайт завжди, бот — лише якщо змінилось те, що він використовує
BOT=""
echo "$CHANGED" | grep -vE "$WEB_ONLY" | grep -q '\.py$' && BOT=1
echo "$CHANGED" | grep -qx 'bot.py' && BOT=1
RESTARTED=1
if [ "$BOT" ]; then say "перезапуск сайту й бота"; systemctl restart voicemon-web voicemon
else say "перезапуск сайту (бот не змінювався)"; systemctl restart voicemon-web; fi

# 6. Перевірка
ok=""
for i in $(seq 1 20); do
    curl -sf http://127.0.0.1:8080/healthz >/dev/null && { ok=1; break; }
    sleep 1
done
[ "$ok" ] || rollback "сайт не відповідає після перезапуску"
if [ "$BOT" ]; then
    sleep 8
    systemctl is-active --quiet voicemon || rollback "бот впав після перезапуску"
fi
if echo "$CHANGED" | grep -qx adminbot.py && systemctl is-enabled --quiet voicemon-admin 2>/dev/null; then
    say "перезапуск бота-адміна"; systemctl restart voicemon-admin || true
fi
echo "$CHANGED" | grep -qx kino_worker.py && say "увага: змінився kino_worker.py — його треба викласти на CT102 окремо"
echo "✓ готово: $(G log -1 --format='%h %s')"
