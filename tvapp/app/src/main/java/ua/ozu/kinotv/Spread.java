package ua.ozu.kinotv;

import java.io.IOException;
import java.io.InputStream;
import java.io.InterruptedIOException;
import java.net.Inet4Address;
import java.net.Inet6Address;
import java.net.InetAddress;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;

/**
 * Один шматок відео кількома з'єднаннями. Кожна вхідна адреса Funnel дає ~20 Мбіт/с на людину, тож беремо файл
 * дрібними діапазонами з кількох адрес одразу: яка швидша, та й бере більше. Тут — лише розподіл і склеювання
 * (без Android і OkHttp, щоб перевірялось звичайним тестом); з'єднання — SpreadLanes.
 *
 * Зайве завантаження буває лише тоді, коли діапазон, на який чекає програвач, застряг: його бере ще хтось, і хто
 * перший — той і є.
 */
final class Spread {
    /** Вимикач усієї затії: false — шматки качаються, як раніше. */
    static final boolean ON = true;

    static final int CHUNK = 1 << 20;              // сайт міряє швидкість віддачі лише від 1 МБ
    static final int WINDOW = 5;                   // стільки діапазонів наперед тримаємо в пам'яті (≈5 МБ)

    /** Один запит діапазону. */
    interface Call {
        Reply execute() throws IOException;

        void cancel();                             // з будь-якого потоку
    }

    static final class Reply {
        int code;
        String contentRange;                       // "bytes a-b/усього"
        InputStream body;
        Map<String, List<String>> headers;
        Runnable close = () -> { };
    }

    /** Скільки байтів щойно прийшло (свій, бо java.util.function — лише з Android 7). */
    interface Received {
        void bytes(int n);
    }

    /** Одна вхідна адреса. Живе довше за шматок: пам'ятає свою швидкість і невдачі. */
    abstract static class Lane {
        volatile long downUntil;                   // нещодавно підвела — поки не чіпаємо
        volatile double rate;                      // байт/мс на останньому діапазоні; 0 — не міряли

        /** Байти [from, to] включно. */
        abstract Call call(long from, long to);
    }

    /** Чому не вийшло: сервер відповів не діапазоном (200) — пробувати знову нема сенсу. */
    static final class NoRange extends IOException {
        NoRange() {
            super("server ignored Range");
        }
    }

    // пороги (не final — тест їх зменшує)
    long stallMs = 2_500;                          // жодного байта стільки — діапазон бере ще одна адреса
    long slowMs = 3_000;                           // повзе в рази повільніше, ніж може інша, — теж
    long laneDownMs = 30_000;
    long giveUpMs = 20_000;                        // читач нічого не отримує — помилка, програвач повторить

    private static final ExecutorService THREADS = Executors.newCachedThreadPool(r -> {
        Thread t = new Thread(r, "spread");
        t.setDaemon(true);
        return t;
    });

    private static final class Attempt {
        final Lane lane;
        final long start = now();
        long last = start;                         // коли прийшли останні байти
        byte[] buf;
        int got;
        Call call;
        boolean cancelled;

        Attempt(Lane lane) {
            this.lane = lane;
        }
    }

    private static final class Chunk {
        int len;
        byte[] data;                               // готовий діапазон
        final List<Attempt> running = new ArrayList<>(2);
    }

    private final Object lock = new Object();
    private final List<Lane> lanes;
    private final long position, length;           // length < 0 — до кінця файлу
    private final Received received;            // байти з мережі (для сторожа швидкості)
    private final Map<Integer, Chunk> chunks = new HashMap<>();
    private long total = -1, end = -1;             // розмір файлу; end — де нам зупинитись
    private int count = 1;                         // доки розмір невідомий — лише перший діапазон
    private int head, offset;                      // який діапазон читають і звідки в ньому
    private int workers;
    private boolean closed;
    private IOException fatal, lastError;
    private Map<String, List<String>> headers;

    Spread(List<Lane> lanes, long position, long length, Received received) {
        this.lanes = lanes;
        this.position = position;
        this.length = length;
        this.received = received;
    }

    private static long now() {
        return System.nanoTime() / 1_000_000;
    }

    /** Запускає завантаження й чекає першої відповіді. Повертає розмір усього файлу. */
    long open() throws IOException {
        synchronized (lock) {
            for (Lane l : lanes) {
                if (l.downUntil > now()) continue;
                workers++;
                THREADS.execute(() -> work(l));
            }
            long deadline = now() + giveUpMs;
            while (total < 0) {
                check(deadline);
                pause(100);
            }
            return total;
        }
    }

    Map<String, List<String>> headers() {
        synchronized (lock) {
            return headers;
        }
    }

    /** Байти по порядку; -1 — усе віддали. */
    int read(byte[] out, int at, int want) throws IOException {
        synchronized (lock) {
            long deadline = now() + giveUpMs;
            while (true) {
                if (closed) throw new IOException("closed");
                if (head >= count) return -1;
                Chunk c = chunks.get(head);
                if (c != null) {
                    byte[] from = c.data;
                    int have = from != null ? c.len : 0;
                    if (from == null) {
                        for (Attempt a : c.running) {          // байти в усіх спроб однакові — беремо, де їх більше
                            if (a.got > have) {
                                have = a.got;
                                from = a.buf;
                            }
                        }
                    }
                    if (have > offset) {
                        int n = Math.min(want, have - offset);
                        System.arraycopy(from, offset, out, at, n);
                        offset += n;
                        if (offset == c.len) {
                            if (c.data == null) finish(c, from);
                            chunks.remove(head);
                            head++;
                            offset = 0;
                            lock.notifyAll();
                        }
                        return n;
                    }
                }
                check(deadline);
                pause(100);
            }
        }
    }

    /** Кидає все; незакінчені з'єднання закриваються, закінчені лишаються для наступного шматка. */
    void close() {
        List<Call> stop = new ArrayList<>();
        synchronized (lock) {
            if (closed) return;
            closed = true;
            for (Chunk c : chunks.values()) {
                for (Attempt a : c.running) {
                    a.cancelled = true;
                    if (a.call != null) stop.add(a.call);
                }
            }
            chunks.clear();
            lock.notifyAll();
        }
        for (Call c : stop) cancelAside(c);
    }

    private static void cancelAside(Call c) {
        THREADS.execute(c::cancel);                // закриття сокета — не з потоку, що покликав
    }

    private void check(long deadline) throws IOException {
        if (fatal != null) throw fatal;
        if (closed) throw new IOException("closed");
        if (workers == 0) throw lastError != null ? lastError : new IOException("no route left");
        if (now() > deadline) throw new IOException("spread stalled");
    }

    private void pause(long ms) throws InterruptedIOException {
        try {
            lock.wait(ms);
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new InterruptedIOException();
        }
    }

    private boolean slow(Attempt a, Lane other, int len) {
        long t = now();
        if (t - a.last > stallMs) return true;
        if (t - a.start <= slowMs || other.rate <= 0 || a.got == 0) return false;
        double left = (len - a.got) * (double) (t - a.start) / a.got;
        return left > 4 * len / other.rate + 500;       // з запасом: на вузькому каналі швидкості самі скачуть
    }

    /** Який діапазон брати цій адресі: перший вільний у вікні, інакше — застряглий, на який чекає читач. */
    private int pick(Lane lane) {
        for (int i = head; i < Math.min(count, head + WINDOW); i++) {
            Chunk c = chunks.get(i);
            if (c == null || c.data == null && c.running.isEmpty()) return i;
        }
        Chunk c = chunks.get(head);
        if (c == null || c.data != null || c.running.isEmpty()) return -1;
        for (Attempt a : c.running) if (a.lane == lane || !slow(a, lane, c.len)) return -1;
        return head;
    }

    private boolean allDone() {
        if (total < 0) return false;
        for (int i = head; i < count; i++) {
            Chunk c = chunks.get(i);
            if (c == null || c.data == null) return false;
        }
        return true;
    }

    private void work(Lane lane) {
        try {
            while (true) {
                int i;
                Chunk c;
                Attempt a;
                long from, to;
                synchronized (lock) {
                    while (true) {
                        if (closed || fatal != null || lane.downUntil > now() || allDone()) return;
                        i = pick(lane);
                        if (i >= 0) break;
                        lock.wait(100);
                    }
                    from = position + (long) i * CHUNK;
                    long stop = end >= 0 ? end : length >= 0 ? position + length : Long.MAX_VALUE;
                    to = Math.min(from + CHUNK, stop) - 1;
                    c = chunks.get(i);
                    if (c == null) {
                        c = new Chunk();
                        c.len = (int) (to - from + 1);
                        chunks.put(i, c);
                    }
                    a = new Attempt(lane);
                    a.call = lane.call(from, to);
                    c.running.add(a);
                }
                run(c, a, from, to);
            }
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
        } catch (RuntimeException | OutOfMemoryError e) {
            synchronized (lock) {
                if (fatal == null) fatal = new IOException(e);
            }
        } finally {
            synchronized (lock) {
                workers--;
                lock.notifyAll();
            }
        }
    }

    private void run(Chunk c, Attempt a, long from, long to) {
        Reply r = null;
        try {
            r = a.call.execute();
            int len = accept(r, c, a, from, to);
            while (true) {
                int got;
                synchronized (lock) {
                    got = a.got;
                    // інша спроба виграла або все кинуто
                    if (a.cancelled || closed || c.data != null && c.data != a.buf) return;
                }
                if (got == len) break;
                int n = r.body.read(a.buf, got, Math.min(len - got, 64 * 1024));
                if (n < 0) throw new IOException("short response");
                received.bytes(n);
                synchronized (lock) {
                    a.got += n;
                    a.last = now();
                    lock.notifyAll();
                }
            }
            r.body.read();                          // кінець відповіді — з'єднання вертається в запас
            synchronized (lock) {
                if (!closed && c.data == null) finish(c, a.buf);
                if (len > CHUNK / 4) a.lane.rate = (double) len / Math.max(1, now() - a.start);
            }
        } catch (IOException | RuntimeException e) {
            synchronized (lock) {
                if (a.cancelled || closed || c.data != null || fatal == e) return;
                // ця адреса відпочиває, діапазон візьме інша; не лишилось жодної — check() віддасть помилку
                a.lane.downUntil = now() + laneDownMs;
                lastError = new IOException(e);         // не SocketTimeout: той схожий на «нас перервали»
            }
        } finally {
            synchronized (lock) {
                c.running.remove(a);
                lock.notifyAll();
            }
            if (r != null) r.close.run();
        }
    }

    /** Перевіряє, що відповідь — саме той діапазон того самого файлу. Повертає його довжину. */
    private int accept(Reply r, Chunk c, Attempt a, long from, long to) throws IOException {
        if (r.code >= 500) throw new IOException("http " + r.code);
        synchronized (lock) {
            if (r.code != 206) {                    // 200, 403, 404, 416… — хай розбирається звичайне з'єднання
                fatal = r.code == 200 ? new NoRange() : new IOException("http " + r.code);
                throw fatal;
            }
            long[] cr = contentRange(r.contentRange);
            if (cr == null || cr[0] != from || cr[1] != Math.min(to, cr[2] - 1) || total >= 0 && cr[2] != total) {
                fatal = new IOException("bad Content-Range");
                throw fatal;
            }
            int len = (int) (cr[1] - cr[0] + 1);
            if (total < 0) {
                total = cr[2];
                end = length < 0 ? total : Math.min(total, position + length);
                count = (int) ((end - position + CHUNK - 1) / CHUNK);
                headers = r.headers;
                c.len = len;                        // перший діапазон просили до відомого розміру
            }
            if (len != c.len) throw new IOException("bad length");
            a.buf = new byte[len];
            a.last = now();
            lock.notifyAll();
            return len;
        }
    }

    /** Діапазон готовий: решту спроб кидаємо; хто тягнув довго й програв — трохи відпочине. Лише під lock. */
    private void finish(Chunk c, byte[] data) {
        c.data = data;
        for (Attempt other : c.running) {
            if (other.buf == data) continue;
            other.cancelled = true;
            if (now() - other.start > slowMs) other.lane.downUntil = now() + laneDownMs;
            if (other.call != null) cancelAside(other.call);
        }
        lock.notifyAll();
    }

    /** {перший, останній, усього} або null. */
    static long[] contentRange(String h) {
        if (h == null || !h.startsWith("bytes ")) return null;
        int dash = h.indexOf('-'), slash = h.indexOf('/');
        if (dash < 0 || slash < dash) return null;
        try {
            long a = Long.parseLong(h.substring(6, dash).trim()), b = Long.parseLong(h.substring(dash + 1, slash).trim()),
                    n = Long.parseLong(h.substring(slash + 1).trim());
            return a >= 0 && b >= a && n > b ? new long[]{a, b, n} : null;
        } catch (NumberFormatException e) {
            return null;
        }
    }

    // ── Які адреси годяться ─────────────────────────────────────────────────

    /**
     * Різні публічні адреси одного виду (IPv4, інакше IPv6). Порожньо — не ділимо: адрес менше двох чи серед них є
     * не публічна (на пристрої увімкнений Tailscale — 100.64/10, домашня мережа тощо).
     */
    static List<InetAddress> usable(InetAddress[] all) {
        List<InetAddress> v4 = new ArrayList<>(), v6 = new ArrayList<>();
        for (InetAddress a : all) {
            if (!isPublic(a)) return new ArrayList<>();
            List<InetAddress> to = a instanceof Inet4Address ? v4 : v6;
            if (!to.contains(a)) to.add(a);
        }
        return v4.size() >= 2 ? v4 : v6.size() >= 2 ? v6 : new ArrayList<>();
    }

    private static boolean isPublic(InetAddress a) {
        if (a.isAnyLocalAddress() || a.isLoopbackAddress() || a.isLinkLocalAddress() || a.isSiteLocalAddress()
                || a.isMulticastAddress()) return false;
        byte[] b = a.getAddress();
        if (a instanceof Inet4Address) return !((b[0] & 0xff) == 100 && (b[1] & 0xc0) == 64) && b[0] != 0;
        return !(a instanceof Inet6Address) || (b[0] & 0xfe) != 0xfc;        // fc00::/7 — і Tailscale теж
    }
}
