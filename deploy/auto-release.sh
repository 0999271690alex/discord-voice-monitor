#!/usr/bin/env bash
# LXC101: запускається root із /usr/local/libexec/voicemon, окремо від робочої копії.
set -euo pipefail
DIR=/opt/voice-monitor
REMOTE=https://github.com/0999271690alex/discord-voice-monitor.git
API=https://api.github.com/repos/0999271690alex/discord-voice-monitor
RELEASE="$(dirname -- "${BASH_SOURCE[0]}")/release.sh"
FAILED="${STATE_DIRECTORY:-/var/lib/voicemon-auto-release}/blocked-sha"

remote=$(timeout --kill-after=5s 30s sudo -u voicemon env GIT_TERMINAL_PROMPT=0 \
    git ls-remote --exit-code --refs "$REMOTE" refs/heads/main)
read -r sha ref <<< "$remote"
[[ "$sha" =~ ^[0-9a-f]{40}$ && "$ref" == refs/heads/main ]] || { echo "Не вдалося прочитати main з GitHub"; exit 1; }

deployed=$(sudo -u voicemon git -C "$DIR" rev-parse HEAD)
[ "$deployed" != "$sha" ] || exit 0
if [ -f "$FAILED" ] && [ "$(cat "$FAILED")" = "$sha" ]; then
    exit 0
fi

# Без status=completed: новіший повторний прогін також має завершитися успішно.
response=$(curl --fail --silent --show-error --max-time 20 \
    --header 'Accept: application/vnd.github+json' \
    --get --data-urlencode "head_sha=$sha" --data-urlencode 'branch=main' \
    --data-urlencode 'event=push' --data-urlencode 'per_page=1' \
    "$API/actions/workflows/ci.yml/runs")
if python3 -c '
import json, sys
data = json.load(sys.stdin)
runs = data["workflow_runs"]
run = runs[0] if runs else {}
if not (run.get("head_sha") == sys.argv[1] and run.get("head_branch") == "main"
        and run.get("event") == "push" and run.get("status") == "completed"
        and run.get("conclusion") == "success"):
    sys.exit(3)
' "$sha" <<< "$response"; then
    echo "CI для ${sha:0:12} завершився успішно"
else
    result=$?
    if [ "$result" -ne 3 ]; then
        echo "Не вдалося перевірити результат CI"
        exit 1
    fi
    echo "Чекаю успішний CI для ${sha:0:12}"
    exit 0
fi

if bash "$RELEASE" --auto "$REMOTE" "$sha"; then
    rm -f -- "$FAILED"
else
    result=$?
    [ "$result" -ne 75 ] || exit 0
    printf '%s\n' "$sha" > "$FAILED"
    echo "Автовикладку ${sha:0:12} призупинено до наступного коміту main або ручної перевірки"
    exit "$result"
fi
