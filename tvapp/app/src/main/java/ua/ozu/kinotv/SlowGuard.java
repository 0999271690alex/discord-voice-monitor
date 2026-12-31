package ua.ozu.kinotv;

import android.net.Uri;
import android.os.SystemClock;

import androidx.annotation.OptIn;
import androidx.media3.common.C;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.datasource.BaseDataSource;
import androidx.media3.datasource.DataSource;
import androidx.media3.datasource.DataSpec;
import androidx.media3.datasource.HttpDataSource;
import androidx.media3.datasource.HttpUtil;
import androidx.media3.datasource.TransferListener;
import androidx.media3.exoplayer.upstream.DefaultLoadErrorHandlingPolicy;
import androidx.media3.exoplayer.upstream.LoadErrorHandlingPolicy;

import java.io.IOException;
import java.io.InputStream;
import java.util.ArrayDeque;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicLong;

import okhttp3.Call;
import okhttp3.ConnectionPool;
import okhttp3.OkHttpClient;
import okhttp3.Protocol;
import okhttp3.Request;
import okhttp3.Response;
import okhttp3.ResponseBody;

/**
 * Сторож «завмерлого» з'єднання. Через Funnel окремий шматок HLS інколи ледь крапає (3,6 МБ за 67 с), хоча нове
 * з'єднання одразу дає повну швидкість. Шматки (.m4s) качаємо своїм OkHttp по HTTP/1.1: там один запит — одне
 * TCP-з'єднання, тож скасування закриває саме його, і повтор не може піти тим самим. ExoPlayer повторює сам і з того
 * ж байта (Range). Решта (списки, субтитри, файли роздач) — як і була.
 *
 * Через публічну адресу шматок ділимо між кількома вхідними адресами Funnel (Spread); будь-яка заминка — назад
 * на одне з'єднання.
 */
@OptIn(markerClass = UnstableApi.class)
final class SlowGuard {
    static final long WINDOW_MS = 7_000;             // стільки дивимось на швидкість
    static final double LOW_BUFFER_S = 15;           // з більшим запасом не чіпаємо
    static final long EMPTY_WINDOW_MS = 4_000;       // запасу нема (старт серії, вже зависло) — людина чекає, рішаємо швидше
    static final double EMPTY_BUFFER_S = 1;
    static final double SLOW_MBIT = 1.0;
    static final int MAX_PER_SEGMENT = 2, MAX_PER_PERIOD = 4;
    static final long PERIOD_MS = 5 * 60_000;        // повільний інтернет — не нескінченні перепідключення

    /** Це ми самі кинули з'єднання — не помилка мережі. */
    static final class Dropped extends IOException {
        Dropped() {
            super("slow connection dropped");
        }
    }

    private static final class Transfer {
        final String key;
        final Runnable cancel;
        final AtomicLong bytes = new AtomicLong();
        volatile long since;                          // коли прийшли заголовки відповіді
        volatile boolean dropped;
        final ArrayDeque<long[]> marks = new ArrayDeque<>();   // {час, байти}; лише головний потік

        Transfer(String key, Runnable cancel) {
            this.key = key;
            this.cancel = cancel;
        }
    }

    private final ConnectionPool pool = new ConnectionPool();
    private final OkHttpClient http = Net.HTTP.newBuilder()
            .connectionPool(pool)
            .protocols(Collections.singletonList(Protocol.HTTP_1_1))   // HTTP/2 вів би повтор тим самим з'єднанням
            .connectTimeout(8, TimeUnit.SECONDS)      // як у стандартному джерелі Media3
            .readTimeout(8, TimeUnit.SECONDS)
            .pingInterval(0, TimeUnit.SECONDS)
            .build();
    private final SpreadLanes spread = new SpreadLanes(http, Net.HOST);     // кілька вхідних адрес одразу
    private final Set<Transfer> live = Collections.newSetFromMap(new ConcurrentHashMap<>());
    private final AtomicLong total = new AtomicLong();
    private volatile boolean fresh;                   // перед наступним запитом викинути й вільні з'єднання
    private volatile long firedAt;
    private final Map<String, Integer> perSegment = new HashMap<>();     // лише головний потік
    private final ArrayDeque<Long> fired = new ArrayDeque<>();           // лише головний потік

    /** Скільки байтів шматків прийшло за весь час. */
    long total() {
        return total.get();
    }

    /**
     * Раз на секунду з головного потоку. Кидає з'єднання, що WINDOW_MS качало набагато повільніше, ніж треба,
     * коли запас малий (запасу нема зовсім — досить EMPTY_WINDOW_MS). Повертає його швидкість у кбіт/с, або -1 — нічого не чіпали.
     */
    int check(double bufferedS, double filmMbit) {
        long now = SystemClock.elapsedRealtime();
        double slow = filmMbit > 0 ? Math.min(SLOW_MBIT, filmMbit * 0.6) : SLOW_MBIT;
        while (!fired.isEmpty() && now - fired.peek() > PERIOD_MS) fired.poll();
        int result = -1;
        for (Transfer t : live) {
            if (t.since == 0 || t.dropped) continue;
            long[] last = t.marks.peekLast();
            if (last != null && now - last[0] > 3_000) t.marks.clear();     // нас не кликали (фон) — міряємо заново
            if (last == null) t.marks.add(new long[]{t.since, 0});
            t.marks.add(new long[]{now, t.bytes.get()});
            while (t.marks.size() > 2 && second(t.marks) <= now - WINDOW_MS) t.marks.poll();
            long window = bufferedS < EMPTY_BUFFER_S ? EMPTY_WINDOW_MS : WINDOW_MS;
            long[] from = t.marks.peek();
            for (long[] m : t.marks) if (m[0] <= now - window) from = m;   // останні window мс
            long ms = now - from[0];
            if (result >= 0 || ms < window) continue;
            double kbit = (t.bytes.get() - from[1]) * 8.0 / ms;
            if (bufferedS >= LOW_BUFFER_S || kbit >= slow * 1000 || fired.size() >= MAX_PER_PERIOD) continue;
            Integer times = perSegment.get(t.key);
            if (times != null && times >= MAX_PER_SEGMENT) continue;
            if (perSegment.size() > 100) perSegment.clear();
            perSegment.put(t.key, times == null ? 1 : times + 1);
            fired.add(now);
            firedAt = now;
            t.dropped = true;
            fresh = true;
            new Thread(t.cancel, "slow-drop").start();             // закриття сокета — не з головного потоку
            result = (int) Math.round(kbit);
        }
        return result;
    }

    private static long second(ArrayDeque<long[]> q) {
        java.util.Iterator<long[]> i = q.iterator();
        i.next();
        return i.next()[0];
    }

    /** Наші скасування: повтор одразу і не наближає помилку програвача. */
    LoadErrorHandlingPolicy errorPolicy() {
        return new DefaultLoadErrorHandlingPolicy() {
            @Override
            public long getRetryDelayMsFor(LoadErrorInfo info) {
                for (Throwable e = info.exception; e != null; e = e.getCause())
                    if (e instanceof Dropped) return 0;
                return super.getRetryDelayMsFor(info);
            }

            @Override
            public int getMinimumLoadableRetryCount(int dataType) {
                // лічильник спроб Media3 спільний з нашими — додаємо їх, щоб на справжні помилки лишалось, як було
                boolean recent = firedAt != 0 && SystemClock.elapsedRealtime() - firedAt < 60_000;
                return super.getMinimumLoadableRetryCount(dataType) + (recent ? MAX_PER_SEGMENT : 0);
            }
        };
    }

    DataSource.Factory sources(DataSource.Factory other) {
        return () -> new Router(other.createDataSource(), new Segment());
    }

    /** .m4s — нашим джерелом, усе інше — стандартним. */
    private static final class Router implements DataSource {
        private final DataSource usual, segment;
        private DataSource active;

        Router(DataSource usual, DataSource segment) {
            this.usual = usual;
            this.segment = segment;
        }

        @Override
        public void addTransferListener(TransferListener l) {
            usual.addTransferListener(l);
            segment.addTransferListener(l);
        }

        @Override
        public long open(DataSpec spec) throws IOException {
            String scheme = spec.uri.getScheme(), path = spec.uri.getPath();
            boolean ours = path != null && path.endsWith(".m4s") && spec.httpMethod == DataSpec.HTTP_METHOD_GET
                    && ("https".equals(scheme) || "http".equals(scheme));
            active = ours ? segment : usual;
            return active.open(spec);
        }

        @Override
        public int read(byte[] buffer, int offset, int length) throws IOException {
            return active.read(buffer, offset, length);
        }

        @Override
        public Uri getUri() {
            return active == null ? null : active.getUri();
        }

        @Override
        public Map<String, List<String>> getResponseHeaders() {
            return active == null ? Collections.emptyMap() : active.getResponseHeaders();
        }

        @Override
        public void close() throws IOException {
            if (active == null) return;
            try {
                active.close();
            } finally {
                active = null;
            }
        }
    }

    private final class Segment extends BaseDataSource {
        private DataSpec spec;
        private Transfer transfer;
        private Response response;
        private InputStream in;
        private Spread many;                                  // замість response/in, коли качаємо кількома адресами
        private java.util.List<Spread.Lane> ways;
        private long left;
        private boolean opened;

        Segment() {
            super(true);
        }

        @Override
        public long open(DataSpec s) throws IOException {
            spec = s;
            transferInitializing(s);
            if (fresh) {
                fresh = false;
                pool.evictAll();
                spread.evict();
            }
            try {
                Request.Builder b = new Request.Builder().url(s.uri.toString()).header("Accept-Encoding", "identity");
                String agent = System.getProperty("http.agent");     // той самий, що в стандартного джерела
                if (agent != null) b.header("User-Agent", agent);
                for (Map.Entry<String, String> h : s.httpRequestHeaders.entrySet()) b.header(h.getKey(), h.getValue());
                if (openSpread(s, b.build())) {
                    opened = true;
                    transferStarted(s);
                    return left;
                }
                String range = HttpUtil.buildRangeRequestHeader(s.position, s.length);
                if (range != null) b.header("Range", range);
                Call call = http.newCall(b.build());
                transfer = new Transfer(s.uri.getPath(), call::cancel);
                response = call.execute();
                int code = response.code();
                ResponseBody body = response.body();
                if (!response.isSuccessful()) {
                    String size = response.header("Content-Range");
                    if (code == 416 && ("bytes */" + s.position).equals(size)) {   // усе вже є
                        left = 0;
                        opened = true;
                        transferStarted(s);
                        return 0;
                    }
                    byte[] text = body.bytes();
                    int status = code;
                    String message = response.message();
                    Map<String, List<String>> headers = response.headers().toMultimap();
                    close();
                    throw new HttpDataSource.InvalidResponseCodeException(status, message, null, headers, s, text);
                }
                long skip = code == 200 ? s.position : 0;      // сервер не зрозумів Range — пропускаємо самі
                long size = body.contentLength();
                left = s.length != C.LENGTH_UNSET ? s.length : size != -1 ? size - skip : C.LENGTH_UNSET;
                in = body.byteStream();
                transfer.since = SystemClock.elapsedRealtime();
                live.add(transfer);
                byte[] junk = skip > 0 ? new byte[16 * 1024] : null;
                while (skip > 0) {
                    int got = in.read(junk, 0, (int) Math.min(skip, junk.length));
                    if (got < 0) throw new IOException("short response");
                    skip -= got;
                    count(got);
                }
            } catch (HttpDataSource.InvalidResponseCodeException e) {
                throw e;
            } catch (IOException | IllegalArgumentException e) {
                IOException cause = transfer != null && transfer.dropped ? new Dropped()
                        : e instanceof IOException ? (IOException) e : new IOException(e);
                close();
                throw HttpDataSource.HttpDataSourceException.createForIOException(cause, s,
                        HttpDataSource.HttpDataSourceException.TYPE_OPEN);
            }
            opened = true;
            transferStarted(s);
            return left;
        }

        /** Кількома адресами одразу; false — не вийшло чи не годиться, тоді звичайним з'єднанням, як завжди. */
        private boolean openSpread(DataSpec s, Request request) throws IOException {
            java.util.List<Spread.Lane> lanes = spread.lanes(request);
            if (lanes == null) return false;
            Transfer t = null;
            try {
                Transfer[] mine = new Transfer[1];
                Spread load = new Spread(lanes, s.position, s.length == C.LENGTH_UNSET ? -1 : s.length, got -> {
                    mine[0].bytes.addAndGet(got);
                    total.addAndGet(got);
                });
                t = mine[0] = new Transfer(s.uri.getPath(), load::close);
                transfer = t;
                many = load;
                ways = lanes;
                long size = load.open();
                t.since = SystemClock.elapsedRealtime();          // як і зі звичайним з'єднанням — після відповіді
                live.add(t);
                left = s.length != C.LENGTH_UNSET ? s.length : size - s.position;
                return true;
            } catch (java.io.InterruptedIOException e) {
                throw e;
            } catch (IOException e) {
                boolean dropped = t != null && t.dropped;
                if (!dropped) spread.failed(e);
                closeSpread();
                if (dropped) throw e;                             // скасував сторож — повторить програвач
                live.remove(t);
                transfer = null;
                return false;
            }
        }

        private void closeSpread() {
            if (many == null) return;
            many.close();
            spread.keep(ways);
            many = null;
            ways = null;
        }

        private void count(int got) {
            transfer.bytes.addAndGet(got);
            total.addAndGet(got);
        }

        @Override
        public int read(byte[] buffer, int offset, int length) throws IOException {
            if (length == 0) return 0;
            if (left == 0 || in == null && many == null) return C.RESULT_END_OF_INPUT;
            int got;
            try {
                int want = left == C.LENGTH_UNSET ? length : (int) Math.min(length, left);
                got = many != null ? many.read(buffer, offset, want) : in.read(buffer, offset, want);
                // скасоване з'єднання може виглядати як кінець файлу — обрізаний шматок за цілий не приймаємо
                if (got < 0 && transfer.dropped) throw new Dropped();
            } catch (IOException e) {
                // повтор програвача піде звичайним з'єднанням з того ж байта
                if (many != null && !transfer.dropped && !(e instanceof java.io.InterruptedIOException)) spread.failed(e);
                throw new HttpDataSource.HttpDataSourceException(transfer.dropped ? new Dropped() : e, spec,
                        PlaybackException.ERROR_CODE_IO_NETWORK_CONNECTION_FAILED,
                        HttpDataSource.HttpDataSourceException.TYPE_READ);
            }
            if (got < 0) return C.RESULT_END_OF_INPUT;
            if (left != C.LENGTH_UNSET) left -= got;
            if (many == null) count(got);                     // з кількох адрес рахуємо, щойно прийшло з мережі
            if (many != null && left == 0) spread.worked();
            bytesTransferred(got);
            return got;
        }

        @Override
        public Uri getUri() {
            if (many != null) return spec.uri;
            return response == null ? null : Uri.parse(response.request().url().toString());
        }

        @Override
        public Map<String, List<String>> getResponseHeaders() {
            if (many != null) return many.headers();
            return response == null ? Collections.emptyMap() : response.headers().toMultimap();
        }

        @Override
        public void close() {
            if (transfer != null) live.remove(transfer);
            closeSpread();
            if (response != null) response.close();
            response = null;
            in = null;
            transfer = null;
            if (opened) {
                opened = false;
                transferEnded();
            }
        }
    }
}
