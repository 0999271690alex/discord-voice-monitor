package ua.ozu.kinotv;

import android.content.Context;
import android.os.Build;

import org.json.JSONObject;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.PrintWriter;
import java.io.StringWriter;
import java.nio.charset.StandardCharsets;
import java.util.Arrays;
import java.util.concurrent.atomic.AtomicBoolean;

import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;

/**
 * Звіти про падіння без сторонніх сервісів: у момент збою — лише файл у приватній теці,
 * на сайт він іде пізніше, коли є сесія, і видаляється тільки після 200.
 */
final class Crash {
    private static final int MAX_TRACE = 8000;
    private static final int MAX_FILES = 10;                     // падає по колу — тримаємо лише найсвіжіші
    private static final int MAX_TRIES = 5;                      // сервер відмовляє (4xx) — стільки разів і викидаємо

    private static File dir;
    private static boolean tv;
    private static final AtomicBoolean sending = new AtomicBoolean();
    private static volatile boolean tried;                       // за один запуск пробуємо раз (і ще раз після нового звіту)

    private Crash() {}

    static void install(Context app) {
        dir = new File(app.getFilesDir(), "crash");
        tv = MainActivity.isTv(app);
        Thread.UncaughtExceptionHandler prev = Thread.getDefaultUncaughtExceptionHandler();
        Thread.setDefaultUncaughtExceptionHandler((thread, error) -> {
            try {
                StringWriter w = new StringWriter();
                error.printStackTrace(new PrintWriter(w));
                save("thread: " + thread.getName() + "\n" + w);
            } catch (Throwable ignored) {                        // звіт не має заважати звичайному падінню
            } finally {
                if (prev != null) prev.uncaughtException(thread, error);
            }
        });
    }

    static synchronized void save(String trace) {
        try {
            if (dir == null || (!dir.isDirectory() && !dir.mkdirs())) return;
            JSONObject o = new JSONObject()
                    .put("v", BuildConfig.VERSION_CODE)          // версія, що впала, а не та, що надсилатиме
                    .put("ver", BuildConfig.VERSION_NAME)
                    .put("device", Build.MANUFACTURER + " " + Build.MODEL)
                    .put("android", Build.VERSION.RELEASE)
                    .put("tv", tv)
                    .put("trace", cut(clean(trace + (minimized() ? "\napp: minimized" : ""))))
                    .put("ts", System.currentTimeMillis() / 1000);
            write(new File(dir, "crash-" + System.currentTimeMillis() + ".json"), o);
            File[] all = files();
            for (int i = 0; i < all.length - MAX_FILES; i++) all[i].delete();
            tried = false;
        } catch (Throwable ignored) {
        }
    }

    /** Чи була програма згорнута (жодного вікна на екрані) — для звітів про нестачу памʼяті. */
    private static boolean minimized() {
        android.app.ActivityManager.RunningAppProcessInfo p = new android.app.ActivityManager.RunningAppProcessInfo();
        android.app.ActivityManager.getMyMemoryState(p);
        return p.importance > android.app.ActivityManager.RunningAppProcessInfo.IMPORTANCE_VISIBLE;
    }

    /** Посилання несуть токени (потік, вхід): лишаємо тільки схему й сервер. */
    private static String clean(String s) {
        return s.replaceAll("\\b([a-zA-Z][a-zA-Z0-9+.-]*://)(?:[^\\s/@]*@)?([^\\s/?#\"'<>)\\]}]*)[^\\s\"'<>)\\]}]*", "$1$2/…")
                .replaceAll("\\?[\\w.%~-]+=[^\\s\"'<>)\\]}]*", "?…")
                .replaceAll("(?i)(token|sig|key|session|auth|cookie|vm_session|vm_lan)=[^\\s&;\"']+", "$1=…");
    }

    /** Початок і кінець: першопричина («Caused by») зазвичай унизу. */
    private static String cut(String s) {
        if (s.length() <= MAX_TRACE) return s;
        return s.substring(0, 5000) + "\n…\n" + s.substring(s.length() - (MAX_TRACE - 5003));
    }

    private static File[] files() {
        File[] f = dir.listFiles((d, name) -> name.endsWith(".json"));
        if (f == null) return new File[0];
        Arrays.sort(f);                                          // у назві час — старі спершу
        return f;
    }

    private static void write(File to, JSONObject o) throws IOException {
        File tmp = new File(to.getPath() + ".tmp");
        try (FileOutputStream out = new FileOutputStream(tmp)) {
            out.write(o.toString().getBytes(StandardCharsets.UTF_8));
            out.getFD().sync();
        }
        if (!tmp.renameTo(to)) tmp.delete();
    }

    private static JSONObject read(File f) {
        try (FileInputStream in = new FileInputStream(f)) {
            byte[] b = new byte[(int) Math.min(f.length(), 100_000)];
            int n = 0, r;
            while (n < b.length && (r = in.read(b, n, b.length - n)) > 0) n += r;
            return new JSONObject(new String(b, 0, n, StandardCharsets.UTF_8));
        } catch (Exception e) {
            return null;
        }
    }

    /** Надіслати накопичене у фоні. Без сесії сайту нічого не робить. Cookie йде лише на Net.BASE. */
    static void send() {
        if (tried || dir == null || files().length == 0 || !Net.cookie().contains("vm_session=")) return;
        if (!sending.compareAndSet(false, true)) return;
        tried = true;
        new Thread(() -> {
            try {
                // без переадресацій: інакше наш Cookie міг би піти за нею на чужий сервер
                OkHttpClient http = Net.HTTP.newBuilder().followRedirects(false).followSslRedirects(false).build();
                for (File f : files()) {
                    if (!sendOne(http, f)) break;
                }
            } catch (Exception e) {
                android.util.Log.w("KinoTV", "crash report not sent: " + e.getClass().getSimpleName());
            } finally {
                sending.set(false);
            }
        }, "crash-send").start();
    }

    /** false — зараз далі не пробуємо (мережа, 429, сервер лежить). */
    private static boolean sendOne(OkHttpClient http, File f) throws Exception {
        JSONObject o = read(f);
        if (o == null) { f.delete(); return true; }
        int tries = o.optInt("tries", 0);
        o.remove("tries");
        Request req = Net.req("/kino/app/crash")
                .header("X-KinoTV", "1")
                .post(RequestBody.create(o.toString(), MediaType.get("application/json")))
                .build();
        try (Response r = http.newCall(req).execute()) {
            int code = r.code();
            if (code == 200) { f.delete(); return true; }
            if (code == 429 || code < 400 || code >= 500) return false;
            if (tries + 1 >= MAX_TRIES) f.delete();
            else write(f, o.put("tries", tries + 1));
            return true;
        }
    }
}
