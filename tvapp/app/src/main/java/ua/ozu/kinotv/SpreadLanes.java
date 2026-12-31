package ua.ozu.kinotv;

import java.io.IOException;
import java.net.InetAddress;
import java.net.Proxy;
import java.net.ProxySelector;
import java.net.URI;
import java.net.UnknownHostException;
import java.util.ArrayList;
import java.util.Collections;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.TimeUnit;

import okhttp3.ConnectionPool;
import okhttp3.Dns;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.Response;

/**
 * З'єднання для Spread: на кожну вхідну адресу сайту — свій OkHttp, якому DNS відповідає саме нею. Адреса в запиті
 * та сама, тож SNI і перевірка сертифіката — по імені сайту, як і завжди.
 */
final class SpreadLanes {
    private static final int MAX_LANES = 3;
    private static final long DNS_MS = 60_000;

    private final OkHttpClient base;
    private final String host;
    private final Map<InetAddress, Way> known = new HashMap<>();
    private List<InetAddress> addresses = Collections.emptyList();
    private long resolved, offUntil;
    private final Backoff backoff = new Backoff();         // паузи 15 → 30 → 60 с
    private boolean retry;

    SpreadLanes(OkHttpClient base, String host) {
        this.base = base;
        this.host = host;
    }

    /** Одна вхідна адреса: своє з'єднання і пам'ять про те, як вона впоралась. */
    private final class Way {
        final ConnectionPool pool = new ConnectionPool(2, 60, TimeUnit.SECONDS);
        final OkHttpClient http;
        double rate;
        long downUntil;

        Way(InetAddress ip) {
            http = base.newBuilder()
                    .dns(name -> name.equals(host) ? Collections.singletonList(ip) : Dns.SYSTEM.lookup(name))
                    .connectionPool(pool)
                    .followRedirects(false)
                    .followSslRedirects(false)
                    .build();
        }
    }

    /** Адреса разом із запитом конкретного шматка; швидкість і невдачі лишаються за адресою. */
    private static final class Bound extends Spread.Lane {
        final Way way;
        final Request request;

        Bound(Way way, Request request) {
            this.way = way;
            this.request = request;
            rate = way.rate;
            downUntil = way.downUntil;
        }

        @Override
        Spread.Call call(long from, long to) {
            okhttp3.Call c = way.http.newCall(request.newBuilder().header("Range", "bytes=" + from + "-" + to).build());
            return new Spread.Call() {
                @Override
                public Spread.Reply execute() throws IOException {
                    Response res = c.execute();
                    Spread.Reply r = new Spread.Reply();
                    r.code = res.code();
                    r.contentRange = res.header("Content-Range");
                    r.body = res.body().byteStream();
                    r.headers = res.headers().toMultimap();
                    r.close = res::close;
                    return r;
                }

                @Override
                public void cancel() {
                    c.cancel();
                }
            };
        }
    }

    /**
     * Шляхи для цього запиту або null — качати, як раніше: не адреса сайту по HTTPS, є проксі, адрес менше двох чи
     * серед них не публічна, нещодавно не вийшло.
     */
    synchronized List<Spread.Lane> lanes(Request request) {
        long now = System.nanoTime() / 1_000_000;
        if (!Spread.ON || !request.url().isHttps() || !request.url().host().equals(host) || now < offUntil) return null;
        if (retry) {                              // пауза минула — пробуємо всі входи, а не лише ті, що вже «відпочили»
            retry = false;
            for (Way w : known.values()) w.downUntil = 0;
        }
        try {
            for (Proxy p : ProxySelector.getDefault().select(URI.create("https://" + host + "/")))
                if (p.type() != Proxy.Type.DIRECT) return null;
            if (resolved == 0 || now - resolved > DNS_MS) {
                addresses = Spread.usable(InetAddress.getAllByName(host));
                resolved = now;
            }
        } catch (UnknownHostException | RuntimeException e) {
            return null;
        }
        List<Spread.Lane> out = new ArrayList<>();
        for (InetAddress ip : addresses) {
            Way w = known.get(ip);
            if (w == null) {
                w = new Way(ip);
                known.put(ip, w);
            }
            if (w.downUntil <= now) out.add(new Bound(w, request));
            if (out.size() == MAX_LANES) break;
        }
        return out.size() >= 2 ? out : null;
    }

    /** Шматок кількома входами дійшов до кінця. */
    synchronized void worked() {
        backoff.succeeded(System.nanoTime() / 1_000_000);
    }

    /** Запам'ятати, як адреси впорались із шматком. */
    synchronized void keep(List<Spread.Lane> used) {
        for (Spread.Lane s : used) {
            Bound b = (Bound) s;
            if (b.rate > 0) b.way.rate = b.rate;
            b.way.downUntil = Math.max(b.way.downUntil, b.downUntil);
        }
    }

    /** Не вийшло: деякий час качаємо, як раніше. Сервер без Range — надовго. */
    synchronized void failed(IOException why) {
        long now = System.nanoTime() / 1_000_000;
        if (why instanceof Spread.NoRange || now >= offUntil) {   // друга відмова під час паузи — та сама заминка
            offUntil = why instanceof Spread.NoRange ? now + 30 * 60_000 : backoff.failed(now);
            retry = true;
        }
        resolved = 0;
    }

    /** Мережа могла змінитись — старі з'єднання й адреси геть. */
    synchronized void evict() {
        for (Way w : known.values()) w.pool.evictAll();
        resolved = 0;
    }
}
