package ua.ozu.kinotv;

import java.util.ArrayDeque;

/**
 * Швидкість інтернету за справжніми завантаженнями програвача (заміри його bandwidth meter) за останні секунди.
 * Поки нічого не качається (буфер повний, пауза), лишається останнє значення.
 */
final class NetSpeed {
    private static final long MIN_SAMPLE = 200_000;          // дрібне (плейлисти, субтитри) міряє затримку, а не швидкість
    private static final long MIN_TOTAL = 512 * 1024;        // менше — ще не вимір
    private static final long WINDOW_MS = 10_000;            // скільки часу саме завантаження враховуємо

    private final ArrayDeque<long[]> samples = new ArrayDeque<>();   // {мс, байти}
    private long ms, bytes;
    private double last;

    void sample(long elapsedMs, long got) {
        if (elapsedMs <= 0 || got < MIN_SAMPLE) return;
        samples.add(new long[]{elapsedMs, got});
        ms += elapsedMs;
        bytes += got;
        while (samples.size() > 1 && ms - samples.peek()[0] >= WINDOW_MS) {
            long[] old = samples.poll();
            ms -= old[0];
            bytes -= old[1];
        }
        if (bytes >= MIN_TOTAL) last = bytes * 8.0 / ms / 1000;
    }

    /** Мбіт/с; 0 — ще не міряли. */
    double mbit() {
        return last;
    }
}
