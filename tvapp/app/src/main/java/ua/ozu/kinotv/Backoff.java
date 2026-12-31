package ua.ozu.kinotv;

/**
 * Скільки качати одним з'єднанням після заминки — 15 с, далі 30 і 60. Коли кілька входів після
 * паузи протримались хвилину, наступна пауза знову 15 с. (Сервер без Range — окремо, 30 хв.)
 */
final class Backoff {
    static final long FIRST_MS = 15_000, MAX_MS = 60_000, STEADY_MS = 60_000;

    private long next = FIRST_MS, until;

    /** Нова заминка. Повертає, до якого часу не ділити. */
    long failed(long now) {
        until = now + next;
        next = Math.min(MAX_MS, next * 2);
        return until;
    }

    /** Шматок кількома входами дійшов до кінця. */
    void succeeded(long now) {
        if (now - until >= STEADY_MS) next = FIRST_MS;
    }
}
