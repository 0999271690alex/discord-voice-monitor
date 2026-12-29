#!/usr/bin/env bash
# Викласти нову версію з перевіркою і відкатом. Від root на сервері бота:
#     bash release.sh /tmp/vm.bundle        (FORCE=1 — не чекати, поки хтось вибирає реліз у Discord)
#     bash release.sh --auto <github-remote> <перевірений-CI-sha>
# Кроки: чекаємо, поки ніхто не посеред вибору → pull → компіляція → тести на копії бази →
# перезапуск → перевірка сайту й бота. Якщо щось не так — повертаємо попередню версію.
set -uo pipefail
AUTO=0
if [ "${1:-}" = --auto ]; then
    AUTO=1
    shift
fi
SRC="${1:?вкажи bundle або git-джерело}"
DIR=/opt/voice-monitor
cd "$DIR" || exit 1
G() { sudo -u voicemon env GIT_TERMINAL_PROMPT=0 git "$@"; }
PY="$DIR/venv/bin/python"
WEB_ONLY='^(web|musicview|musiccontrol|ytm_public|kinoweb|kinonew|kinofun|kinoguide|bdayweb|gamelinks|adminbot|kinospeed|roomspeed|kino_netlog|kino_netpage|kino_imdb)\.py$|^scripts/|^static/|^tests/|^deploy/|^tvapp/|\.md$|^kino_worker\.py$'

say() { echo "▸ $*"; }
die() { echo "✗ $*"; exit 1; }
defer() { say "$*"; exit 75; }

exec 9>/run/voicemon-release.lock || die "не вдалося відкрити блокування викладки"
flock -n 9 || defer "інша викладка вже триває"

quiet_site() {
    local log
    log=$(journalctl -u voicemon-web --since '-3 min' --no-pager --quiet) || return 2
    # /sv/ — програма грає роздачу файлом напряму: без нього такий глядач був невидимий
    [[ ! "$log" =~ api/pos|m3u8|/ws/|/sw/|/sv/|m4s ]]
}

# Скрипт — root, а venv, код і .env належать користувачу voicemon: усе звідти виконуємо лише від voicemon.
busy() {
    runuser -u voicemon -- "$PY" -I - <<'EOF'
import sqlite3
c = sqlite3.connect("file:data/voice.db?mode=ro", uri=True)
print(c.execute("SELECT COUNT(*) FROM kino_items WHERE state IN ('meta','choosing')").fetchone()[0])
EOF
}

UNITS=(voicemon-web)
RESTARTED=
rollback() {
    trap - EXIT
    echo "✗ $1 — повертаю попередню версію $(echo "$OLD" | cut -c1-7)"
    G reset -q --hard "$OLD" || die "не вдалося відновити попередні файли"
    if [ "${RESTARTED:-}" ]; then
        systemctl restart "${UNITS[@]}" || die "не вдалося відновити служби"
        sleep 3
        curl -sf --max-time 5 http://127.0.0.1:8080/healthz >/dev/null && echo "  стара версія працює" || echo "  !!! і стара версія не піднялась — дивись journalctl -u voicemon-web"
    fi
    exit "${2:-1}"
}

# 1. Ніхто не посеред вибору релізу в Discord (перезапуск бота зламав би кнопки)
if [ "$AUTO" = 1 ]; then
    n=$(busy) || defer "не вдалося перевірити активний вибір релізів"
    [ "$n" = 0 ] || defer "хтось вибирає реліз у Discord"
elif [ -z "${FORCE:-}" ]; then
    for i in $(seq 1 30); do
        n=$(busy) || n=0
        [ "$n" = 0 ] && break
        [ "$i" = 1 ] && say "хтось вибирає реліз у Discord ($n) — чекаю до 5 хв…"
        sleep 10
    done
    [ "$n" = 0 ] || die "досі хтось вибирає реліз — спробуй пізніше або FORCE=1"
fi

OLD=$(G rev-parse HEAD) || die "не вдалося прочитати поточний коміт"
if [ "$AUTO" = 1 ]; then
    NEW="${2:?для автодеплою потрібен SHA з успішним CI}"
    [[ "$NEW" =~ ^[0-9a-f]{40}$ ]] || die "неправильний SHA автодеплою"
    if [ "$OLD" = "$NEW" ]; then exit 0; fi
    [ "$(G symbolic-ref --quiet --short HEAD)" = main ] || die "автодеплой можливий лише на main"
    G diff --quiet HEAD -- || die "є зміни у файлах сервера"
    timeout --kill-after=5s 30s sudo -u voicemon env GIT_TERMINAL_PROMPT=0 \
        git fetch -q --no-tags "$SRC" refs/heads/main || defer "не вдалося оновити main з GitHub"
    [ "$(G rev-parse FETCH_HEAD)" = "$NEW" ] || defer "main змінилася під час перевірки CI"
    G merge-base --is-ancestor "$OLD" "$NEW" || die "серверна main розійшлася з GitHub"
    CHANGED=$(G diff --name-only "$OLD" "$NEW") || die "не вдалося прочитати список змін"
    if grep -qx requirements.txt <<< "$CHANGED"; then
        die "змінилися залежності — виклади вручну, щоб перевірити живе Python-оточення"
    fi
    if ! grep -qvE '^([.]github|tests|deploy|tvapp)/|[.]md$|^kino_worker[.]py$' <<< "$CHANGED"; then
        G merge -q --ff-only "$NEW" || die "git merge не вдався"
        say "лише службові файли — служби не потребують перезапуску"
        exit 0
    fi
    quiet_site || defer "є глядачі або журнал сайту недоступний"
    trap 'exit 1' HUP INT TERM
    trap 'rollback "перервано автоматичну викладку"' EXIT
    G merge -q --ff-only "$NEW" || rollback "git merge не вдався"
    [ "$(G rev-parse HEAD)" = "$NEW" ] || rollback "не вдалося перейти на перевірений коміт"
else
    G pull -q --ff-only "$SRC" main || die "git pull не вдався"
    NEW=$(G rev-parse HEAD) || die "не вдалося прочитати новий коміт"
    if [ "$OLD" = "$NEW" ]; then say "нічого нового ($(G log -1 --format='%h %s'))"; exit 0; fi
    CHANGED=$(G diff --name-only "$OLD" "$NEW") || die "не вдалося прочитати список змін"
fi
say "оновлення $(echo "$OLD" | cut -c1-7) → $(echo "$NEW" | cut -c1-7):"
G log --format='    %h %s' "$OLD..$NEW"

# 2. Залежності, якщо змінились
if echo "$CHANGED" | grep -qx requirements.txt; then
    say "встановлюю залежності"
    sudo -u voicemon "$DIR/venv/bin/pip" install -q -r requirements.txt || rollback "pip install"
fi

# 3. Компіляція всіх .py
say "компіляція"
ERR=$(sudo -u voicemon "$PY" -m py_compile ./*.py 2>&1) || { echo "$ERR" | tail -6; rollback "синтаксична помилка"; }

# 4. Тести на копії бази
if [ "$AUTO" = 1 ] && [ ! -f tests/smoke.py ]; then
    rollback "немає перевірки tests/smoke.py"
fi
if [ -f tests/smoke.py ]; then
    say "тести на копії бази"
    # Секрети з .env передаємо через середовище, а не аргументами команди: sudo пише аргументи в журнал (journal).
    # .env читає вже сам voicemon: змінні з нього (LD_PRELOAD, PATH…) не повинні потрапити в root-процес.
    OUT=$(timeout --kill-after=5s 3m runuser -u voicemon -- \
        bash -c 'set -f; export $(grep -v "^#" .env | xargs); exec "$1" tests/smoke.py' _ "$PY" 2>&1)
    RC=$?
    echo "$OUT" | grep -E '✓|✗|^  -|Повільно|^ +[0-9]{3} ' | grep -vE '^ +200 ' | sed 's/^/    /'
    [ "$RC" = 0 ] && grep -q '✓ усе гаразд' <<< "$OUT" || rollback "тести не пройшли"
fi

# 5. Перезапуск: сайт завжди, бот — лише якщо змінилось те, що він використовує
BOT=""
echo "$CHANGED" | grep -vE "$WEB_ONLY" | grep -q '\.py$' && BOT=1
echo "$CHANGED" | grep -qx 'bot.py' && BOT=1
[ -z "$BOT" ] || UNITS+=(voicemon)
if grep -qx adminbot.py <<< "$CHANGED" && systemctl is-active --quiet voicemon-admin; then
    UNITS+=(voicemon-admin)
fi
if [ "$AUTO" = 1 ]; then
    remote=$(timeout --kill-after=5s 30s sudo -u voicemon env GIT_TERMINAL_PROMPT=0 \
        git ls-remote --exit-code --refs "$SRC" refs/heads/main) || rollback "не вдалося повторно перевірити main" 75
    [ "$remote" = "$NEW"$'\t'refs/heads/main ] || rollback "main змінилася під час тестів" 75
    n=$(busy) && [ "$n" = 0 ] || rollback "хтось вибирає реліз або база недоступна" 75
    quiet_site || rollback "зʼявилися глядачі або журнал сайту недоступний" 75
fi
RESTARTED=1
say "перезапуск: ${UNITS[*]}"
systemctl restart "${UNITS[@]}" || rollback "не вдалося перезапустити служби"

# 6. Перевірка
ok=""
for i in $(seq 1 20); do
    curl -sf --max-time 5 http://127.0.0.1:8080/healthz >/dev/null && { ok=1; break; }
    sleep 1
done
[ "$ok" ] || rollback "сайт не відповідає після перезапуску"
if [ "${#UNITS[@]}" -gt 1 ]; then
    sleep 8
    for unit in "${UNITS[@]:1}"; do
        systemctl is-active --quiet "$unit" || rollback "$unit впав після перезапуску"
    done
fi
trap - EXIT
grep -qxE 'watchdog[.]py|deploy/(release|auto-release)[.]sh' <<< "$CHANGED" && \
    say "увага: змінились root-скрипти — їхні копії в /usr/local/libexec/voicemon оновить лише deploy/ship.sh"
echo "$CHANGED" | grep -qx kino_worker.py && say "увага: змінився kino_worker.py — його треба викласти на CT102 окремо"
echo "✓ готово: $(G log -1 --format='%h %s')"
