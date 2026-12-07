#!/bin/sh
# Перед кожним стартом kino-worker (ExecStartPre, від root): поставити нову версію, якщо ship.sh її поклав,
# або повернути попередню, якщо нова не протрималась 15 с (тоді лишився файл-позначка .worker-trial).
cd /opt/kino || exit 0
TRIAL=/srv/kino/.worker-trial
if [ -f "$TRIAL" ]; then
    rm -f "$TRIAL"
    if [ -f kino_worker.py.prev ]; then
        install -o kino -g kino -m 644 kino_worker.py.prev kino_worker.py
        echo "kino-worker: нова версія не встояла — повернув попередню"
    fi
    rm -f kino_worker.py.next
    exit 0
fi
if [ -f kino_worker.py.next ]; then
    if python3 -m py_compile kino_worker.py.next; then
        cp -p kino_worker.py kino_worker.py.prev
        install -o kino -g kino -m 644 kino_worker.py.next kino_worker.py
        install -o kino -g kino -m 644 /dev/null "$TRIAL"
        echo "kino-worker: поставив нову версію"
    fi
    rm -f kino_worker.py.next
fi
exit 0
