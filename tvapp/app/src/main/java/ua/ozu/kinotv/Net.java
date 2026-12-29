package ua.ozu.kinotv;

import android.Manifest;
import android.content.Context;
import android.content.pm.PackageManager;
import android.net.Uri;
import android.os.Build;
import android.os.Handler;
import android.os.Looper;
import android.webkit.CookieManager;

import org.json.JSONObject;

import java.io.IOException;
import java.net.Inet4Address;
import java.net.InetAddress;
import java.net.NetworkInterface;
import java.util.Collections;
import java.util.concurrent.TimeUnit;

import okhttp3.Call;
import okhttp3.Callback;
import okhttp3.MediaType;
import okhttp3.OkHttpClient;
import okhttp3.Request;
import okhttp3.RequestBody;
import okhttp3.Response;
import okhttp3.ResponseBody;

/** Запити до сайту кінозалу з тією ж сесією (кукі), що й у WebView. */
final class Net {
    static final String BASE = BuildConfig.BASE_URL;
    static final String HOST = Uri.parse(BASE).getHost();

    static final OkHttpClient HTTP = new OkHttpClient.Builder()
            .connectTimeout(10, TimeUnit.SECONDS)
            .readTimeout(20, TimeUnit.SECONDS)
            .pingInterval(20, TimeUnit.SECONDS)
            .build();

    private static final Handler MAIN = new Handler(Looper.getMainLooper());
    private static final MediaType JSON = MediaType.get("application/json; charset=utf-8");

    interface Result<T> { void on(T value); }

    private Net() {}

    static String cookie() {
        String c = CookieManager.getInstance().getCookie(BASE);
        return c == null ? "" : c;
    }

    static Request.Builder req(String path) {
        return new Request.Builder().url(BASE + path).header("Cookie", cookie()).header("Origin", BASE)
                .header("User-Agent", "KinoTV/1 v" + BuildConfig.VERSION_CODE);   // версія — щоб було видно в журналі сайту
    }

    /** GET → JSON на головному потоці; помилка — текстом. */
    static void getJson(String path, Result<JSONObject> ok, Result<String> fail) {
        HTTP.newCall(req(path).get().build()).enqueue(new Callback() {
            @Override public void onFailure(Call call, IOException e) {
                MAIN.post(() -> fail.on("немає зв'язку з сервером (Tailscale увімкнено?)"));
            }

            @Override public void onResponse(Call call, Response r) {
                try (ResponseBody b = r.body()) {
                    String text = b.string();
                    if (r.code() == 401) { MAIN.post(() -> fail.on("login")); return; }
                    if (!r.isSuccessful()) { MAIN.post(() -> fail.on("сервер відповів " + r.code())); return; }
                    JSONObject j = new JSONObject(text);
                    MAIN.post(() -> ok.on(j));
                } catch (Exception e) {
                    MAIN.post(() -> fail.on("дивна відповідь сервера"));
                }
            }
        });
    }

    /** POST JSON без очікування відповіді (позиція перегляду). */
    static void postJson(String path, JSONObject body) {
        HTTP.newCall(req(path).post(RequestBody.create(body.toString(), JSON)).build()).enqueue(new Callback() {
            @Override public void onFailure(Call call, IOException e) {}

            @Override public void onResponse(Call call, Response r) { r.close(); }
        });
    }

    /** Єдина адреса в домашній мережі, куди дозволено відкритий трафік (див. network_security_config.xml). */
    private static final String LAN_PREFIX = "http://192.168.1.198";
    private static final OkHttpClient LAN = HTTP.newBuilder()
            .connectTimeout(800, TimeUnit.MILLISECONDS).readTimeout(1500, TimeUnit.MILLISECONDS).build();
    private static long lanBadUntil;                 // удома нема — не питаємо знову кілька хвилин

    /**
     * Удома відео беремо напряму з сервера по локальній мережі: через Tailscale весь потік шифрує процесор ТВ
     * (≈ ціле ядро), і слабкий ТВ гальмує. Не вдома чи сервер не відповів — лишаємо звичайну адресу.
     * Кладе в відповідь "lan_ok" (адреса сервера в локалці) — решта коду підміняє нею початок посилання.
     */
    static void lanize(Context c, JSONObject j, Runnable done) {
        String lan = j.optString("lan", "");
        // без дозволу (Android 17) не пробуємо: не чекаємо даремно й не записуємо «локалка не відповідає»
        if (!lan.startsWith(LAN_PREFIX) || !lanAllowed(c) || System.currentTimeMillis() < lanBadUntil) { done.run(); return; }
        pingLan(lan,
                () -> { try { j.put("lan_ok", lan); } catch (Exception ignored) { } done.run(); },
                () -> { lanFailed(); done.run(); });
    }

    /** Android 17 пускає в домашню мережу лише з окремим дозволом; раніші — завжди. */
    static boolean lanAllowed(Context c) {
        return Build.VERSION.SDK_INT < 37
                || c.checkSelfPermission(Manifest.permission.ACCESS_LOCAL_NETWORK) == PackageManager.PERMISSION_GRANTED;
    }

    /** Чи є сенс просити дозвіл: його нема, сервер каже, що людина може бути вдома (lan_home), і сам пристрій — у тій
     *  самій підмережі, що й сервер. Друзі зі своїх домівок запиту не бачать. */
    static boolean lanWorthAsking(Context c, JSONObject j) {
        if (lanAllowed(c) || !j.optBoolean("lan_home") || !j.optString("lan", "").startsWith(LAN_PREFIX)) return false;
        String host = Uri.parse(LAN_PREFIX).getHost();
        String subnet = host.substring(0, host.lastIndexOf('.') + 1);
        try {
            for (NetworkInterface i : Collections.list(NetworkInterface.getNetworkInterfaces()))
                for (InetAddress a : Collections.list(i.getInetAddresses()))
                    if (a instanceof Inet4Address && a.getHostAddress().startsWith(subnet)) return true;
        } catch (Exception ignored) {                            // не дізнались — не питаємо
        }
        return false;
    }

    /** Дозвіл щойно дали — давня невдача локальної адреси вже не рахується. */
    static void lanReset() {
        lanBadUntil = 0;
    }

    /** Чи відповідає локальна адреса (чекаємо мить). Обидві відповіді приходять у головний потік. */
    static void pingLan(String lan, Runnable alive, Runnable gone) {
        ping(LAN, lan, alive, gone);
    }

    /** Те саме для звичайної адреси — з нормальним терпінням: мобільний інтернет буває повільний. */
    static void pingPublic(Runnable alive, Runnable gone) {
        ping(HTTP, BASE, alive, gone);
    }

    private static void ping(OkHttpClient client, String base, Runnable alive, Runnable gone) {
        client.newCall(new Request.Builder().url(base + "/kino/lanping").header("User-Agent", "KinoTV/1").build())
                .enqueue(new Callback() {
                    @Override public void onFailure(Call call, IOException e) {
                        MAIN.post(gone);
                    }

                    @Override public void onResponse(Call call, Response r) {
                        boolean ok = false;
                        try (ResponseBody b = r.body()) { ok = r.isSuccessful() && "ok".equals(b.string()); }
                        catch (Exception ignored) { }
                        MAIN.post(ok ? alive : gone);
                    }
                });
    }

    /** Посилання на потік: удома (lan_ok) — з локальної адреси, інакше як є. */
    static String viaLan(JSONObject j, String url) {
        String lan = j.optString("lan_ok", "");
        return !lan.isEmpty() && url.startsWith(BASE) ? lan + url.substring(BASE.length()) : url;
    }

    /** Зворотне до viaLan: посилання з локальної адреси lan — на звичайну. */
    static String viaPublic(String lan, String url) {
        return url.startsWith(lan) ? BASE + url.substring(lan.length()) : url;
    }

    /** Локальна адреса перестала відповідати (вийшли з дому) — кілька хвилин не пробуємо її. */
    static void lanFailed() {
        lanBadUntil = System.currentTimeMillis() + 5 * 60_000;
    }
}
