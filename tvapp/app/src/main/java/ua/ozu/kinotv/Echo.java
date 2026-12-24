package ua.ozu.kinotv;

/**
 * Свої дії (пауза, старт, перемотка) ще летять до сервера: стани кімнати, які він розіслав ДО них (і відлуння
 * попередніх своїх), уже застарілі — інакше друга перемотка «відскакувала» на місце першої. Те саме, що mineN у
 * static/kino.js. Сервер шле стани по черзі, тож усе до відлуння останньої своєї дії вона й так перекриває.
 */
final class Echo {
    private static final long LOST_MS = 4000;          // відлуння загубилось — не чекаємо вічно
    private int waiting;
    private long sentAt;

    /** Відправили свою play/pause/seek. */
    void sent(long now) {
        waiting++;
        sentAt = now;
    }

    /** Сервер відповів «drop»: дію відкинуто, відлуння не буде. */
    void dropped() {
        if (waiting > 0) waiting--;
    }

    /** З'єднання нема: відлуння зі старого вже не прийдуть. */
    void reset() {
        waiting = 0;
    }

    /** Прийшов стан кімнати; mine — це відлуння нашої play/pause/seek. true — стан застарілий, не підганяємось. */
    boolean stale(long now, boolean mine) {
        if (waiting > 0 && now - sentAt > LOST_MS) waiting = 0;
        if (waiting == 0) return false;
        if (mine) waiting--;
        return !mine || waiting > 0;
    }
}
