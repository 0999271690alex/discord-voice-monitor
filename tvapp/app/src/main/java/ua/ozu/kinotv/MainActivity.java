package ua.ozu.kinotv;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.app.UiModeManager;
import android.content.Context;
import android.content.Intent;
import android.content.res.Configuration;
import android.graphics.Color;
import android.net.Uri;
import android.os.Bundle;
import android.text.TextUtils;
import android.view.WindowInsets;
import android.content.pm.ActivityInfo;
import android.view.View;
import android.webkit.CookieManager;
import android.webkit.WebChromeClient;
import android.webkit.JavascriptInterface;
import android.webkit.RenderProcessGoneDetail;
import android.webkit.WebResourceError;
import android.webkit.WebResourceRequest;
import android.webkit.WebSettings;
import android.webkit.WebView;
import android.webkit.WebViewClient;
import android.widget.FrameLayout;
import android.widget.Toast;

/**
 * Каталог, вхід і керування — це сам сайт у WebView (на ТБ — у режимі для пульта).
 * Кнопка «Дивитись» на сайті кличе KinoTV.play(), і відео грає рідний програвач Android.
 */
public class MainActivity extends Activity {
    private static final String[] ALLOWED = {"/kino", "/logout", "/__t"};
    private WebView web;
    private FrameLayout root;
    private View fullView;                                       // відео сайту на весь екран
    private WebChromeClient.CustomViewCallback fullCb;
    private boolean reloadOnResume;
    private String page;                                         // остання сторінка, на яку можна повернутись
    private String pending;                                      // рендерер помер, поки нас не видно: вантажити, як покажемось
    private boolean shown;                                       // між onStart і onStop
    private long lastPlay;                                       // коли востаннє відкривали програвач
    static final String EXTRA_RELOGIN = "relogin";               // програвач: вхід закінчився — на сторінку входу

    static boolean isTv(Context c) {
        UiModeManager m = (UiModeManager) c.getSystemService(Context.UI_MODE_SERVICE);
        return m != null && m.getCurrentModeType() == Configuration.UI_MODE_TYPE_TELEVISION;
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        root = new FrameLayout(this);                 // телефон: не залазити під статус-бар і жести
        root.setBackgroundColor(Color.rgb(21, 20, 18));
        root.setOnApplyWindowInsetsListener((v, insets) -> {
            v.setPadding(insets.getSystemWindowInsetLeft(), insets.getSystemWindowInsetTop(),
                    insets.getSystemWindowInsetRight(), insets.getSystemWindowInsetBottom());
            return insets.consumeSystemWindowInsets();
        });
        setContentView(root);
        makeWeb();

        if (android.os.Build.VERSION.SDK_INT >= 33) {
            // Android 16+: жест «назад» більше не приходить як KEYCODE_BACK — ловимо через диспетчер
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        if (state == null) web.loadUrl(Net.BASE + (getIntent().getBooleanExtra(EXTRA_RELOGIN, false)
                ? "/kino/login" : BuildConfig.START_PATH));
        else restore(state);
    }

    /** Система вбила програму у фоні — на ту саму сторінку, а не на головну. Свіжий запуск сюди не заходить. */
    private void restore(Bundle state) {
        String saved = state.getString("page");
        page = restorable(saved) ? saved : null;
        android.webkit.WebBackForwardList list = web.restoreState(state);   // разом з історією для «Назад»
        android.webkit.WebHistoryItem now = list == null ? null : list.getCurrentItem();
        if (now == null || !restorable(now.getUrl())) web.loadUrl(page != null ? page : Net.BASE + "/kino");
    }

    /** Лише звичайні сторінки свого кінозалу: відкрити вдруге нічого не зробить. Не «Локалка» (одноразовий токен),
     *  не вихід, не API і не файли для VLC. Форми сюди не повторюються: WebView сам їх не надсилає вдруге. */
    private static boolean restorable(String url) {
        if (url == null || !url.startsWith(Net.BASE + "/")) return false;
        String p = Uri.parse(url).getPath();
        if (p == null) return false;
        if (p.equals(BuildConfig.START_PATH)) return true;
        return (p.equals("/kino") || p.startsWith("/kino/")) && !p.startsWith("/kino/lan")
                && !p.startsWith("/kino/api/") && !p.startsWith("/kino/sv/") && !p.startsWith("/kino/m/");
    }

    /** WebView з усіма налаштуваннями: на старті й заново, якщо його процес-рендерер помер. */
    @SuppressLint({"SetJavaScriptEnabled", "AddJavascriptInterface"})
    private void makeWeb() {
        web = new WebView(this);
        web.setBackgroundColor(Color.rgb(21, 20, 18));
        root.addView(web, 0, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                FrameLayout.LayoutParams.MATCH_PARENT));

        WebSettings s = web.getSettings();
        s.setJavaScriptEnabled(true);
        s.setDomStorageEnabled(true);
        s.setUserAgentString(s.getUserAgentString() + " KinoTV/1 v" + BuildConfig.VERSION_CODE + (isTv(this) ? " TV" : ""));
        s.setSupportZoom(false);
        CookieManager.getInstance().setAcceptCookie(true);
        CookieManager.getInstance().setAcceptThirdPartyCookies(web, false);

        web.addJavascriptInterface(new Bridge(), "KinoTV");
        web.setWebChromeClient(new WebChromeClient() {           // кнопка ⛶ у плеєрі сайту
            @Override
            public void onShowCustomView(View view, CustomViewCallback cb) {
                if (fullView != null) { cb.onCustomViewHidden(); return; }
                fullView = view;
                fullCb = cb;
                root.addView(view, new FrameLayout.LayoutParams(FrameLayout.LayoutParams.MATCH_PARENT,
                        FrameLayout.LayoutParams.MATCH_PARENT));
                root.setPadding(0, 0, 0, 0);
                getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN
                        | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY);
                setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_SENSOR_LANDSCAPE);
            }

            @Override
            public void onHideCustomView() {
                exitFull();
            }
        });
        web.setWebViewClient(new WebViewClient() {
            @Override
            public boolean shouldOverrideUrlLoading(WebView view, WebResourceRequest r) {
                Uri u = r.getUrl();
                String scheme = u.getScheme() == null ? "" : u.getScheme();
                if (scheme.equals("vlc") || scheme.equals("intent")) {    // «відкрити у VLC»
                    String target = vlcTarget(u.toString());
                    if (target != null) openVlc(target);
                    return true;
                }
                if (Net.HOST.equals(u.getHost())) {
                    if (u.getPath() != null && u.getPath().startsWith("/kino/sv/")) { openVlc(u.toString()); return true; }
                    String path = u.getPath() == null ? "/" : u.getPath();
                    for (String ok : ALLOWED) if (path.startsWith(ok)) return false;   // кінозал і вхід
                    view.loadUrl(Net.BASE + "/kino");            // у програмі — лише кінозал
                    return true;
                }
                // чужі сайти (Толока, TMDB…) — у звичайному браузері, не тут: міст KinoTV лише для свого сайту
                if (scheme.equals("https") || scheme.equals("http")) {
                    try {
                        startActivity(new Intent(Intent.ACTION_VIEW, u).addCategory(Intent.CATEGORY_BROWSABLE));
                        return true;
                    } catch (android.content.ActivityNotFoundException ignored) {
                    }
                }
                Toast.makeText(MainActivity.this, "Це посилання тут не відкривається", Toast.LENGTH_SHORT).show();
                return true;
            }

            @Override
            public void doUpdateVisitedHistory(WebView view, String url, boolean isReload) {
                if (restorable(url)) page = url;                 // і переходи без перезавантаження сторінки
            }

            @Override
            public void onReceivedError(WebView view, WebResourceRequest r, WebResourceError e) {
                if (r.isForMainFrame()) offline(String.valueOf(e.getDescription()));
            }

            @Override
            public void onPageFinished(WebView view, String url) {
                CookieManager.getInstance().flush();
                if (url.startsWith(Net.BASE)) Crash.send();      // сайт відкрився — віддати звіти про минулі падіння
            }

            // Без цього смерть рендерера (збій чи нестача памʼяті) мовчки закривала всю програму
            @android.annotation.TargetApi(26)
            @Override
            public boolean onRenderProcessGone(WebView view, RenderProcessGoneDetail d) {
                rendererGone(view, d.didCrash());
                return true;
            }
        });
        web.setDownloadListener((url, ua, cd, mime, len) -> {
            Uri du = Uri.parse(url);
            if (Net.HOST.equals(du.getHost()) && du.getPath() != null && du.getPath().startsWith("/kino/sv/")) {
                openVlc(url);                                    // список для VLC — одразу у VLC, а не качати
                return;
            }
            try {
                startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(url)));
            } catch (android.content.ActivityNotFoundException e) {
                Toast.makeText(this, "Нема браузера — скористайся Downloader", Toast.LENGTH_LONG).show();
            }
        });
    }

    private static long rendererGoneAt, lastGoneAt;

    private void rendererGone(WebView dead, boolean crashed) {
        Crash.save("WebView renderer " + (crashed ? "crashed" : "killed by system (low memory)")
                + "\nwebview: " + webViewVersion());
        if (dead != web || isFinishing() || isDestroyed()) return;
        long now = android.os.SystemClock.elapsedRealtime();
        boolean again = crashed && rendererGoneAt != 0 && now - rendererGoneAt < 30_000;
        if (crashed) rendererGoneAt = now;
        boolean quick = lastGoneAt != 0 && now - lastGoneAt < 30_000;    // вдруге поспіль — може, сама сторінка завелика
        lastGoneAt = now;
        fullCb = null;                                           // колбек мертвого WebView не кличемо
        exitFull();
        root.removeView(dead);
        dead.destroy();
        makeWeb();
        if (again) {                                             // вдруге поспіль — не крутимо по колу
            Toast.makeText(getApplicationContext(), "Сторінка кінозалу двічі впала — відкрий програму ще раз",
                    Toast.LENGTH_LONG).show();
            finish();
            return;
        }
        String back = page != null && !quick ? page : Net.BASE + "/kino";
        if (shown) web.loadUrl(back);
        else pending = back;                                     // у фоні памʼяті не займаємо
    }

    private static String webViewVersion() {
        if (android.os.Build.VERSION.SDK_INT < 26) return "?";
        android.content.pm.PackageInfo p = WebView.getCurrentWebViewPackage();
        return p == null ? "?" : p.versionName;
    }

    static final String VLC = "org.videolan.vlc";

    /** Куди веде «відкрити у VLC»: лише посилання на свій сайт (vlc://https://… або intent://…;package=VLC). */
    private static String vlcTarget(String url) {
        String t = null;
        if (url.startsWith("vlc://")) t = url.substring(6);
        else if (url.startsWith("intent://")) {
            try {
                Intent i = Intent.parseUri(url, Intent.URI_INTENT_SCHEME);
                if (i.getData() != null) t = i.getData().toString();
            } catch (java.net.URISyntaxException ignored) {
            }
        }
        if (t == null || !t.startsWith("http")) return null;
        return Net.HOST.equals(Uri.parse(t).getHost()) ? t : null;
    }

    void openVlc(String url) {
        openVlc(this, url);
    }

    /** Відкрити у VLC; нема VLC — Play Маркет на його сторінці. Кличе і програвач («не тягне це відео»). */
    static void openVlc(Activity a, String url) {
        try {
            a.startActivity(new Intent(Intent.ACTION_VIEW).setDataAndType(Uri.parse(url), "video/*").setPackage(VLC));
        } catch (android.content.ActivityNotFoundException e) {
            Toast.makeText(a, "Спершу встанови VLC — відкриваю Play Маркет", Toast.LENGTH_LONG).show();
            try {
                a.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("market://details?id=" + VLC)));
            } catch (android.content.ActivityNotFoundException e2) {
                try {
                    a.startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse("https://play.google.com/store/apps/details?id=" + VLC)));
                } catch (android.content.ActivityNotFoundException ignored) {
                }
            }
        }
    }

    private void exitFull() {
        if (fullView == null) return;
        root.removeView(fullView);
        fullView = null;
        if (fullCb != null) fullCb.onCustomViewHidden();
        fullCb = null;
        getWindow().getDecorView().setSystemUiVisibility(View.SYSTEM_UI_FLAG_VISIBLE);
        setRequestedOrientation(ActivityInfo.SCREEN_ORIENTATION_UNSPECIFIED);
        root.requestApplyInsets();
    }

    private void offline(String why) {
        String html = "<html><body style='background:#151412;color:#eee;font:20px sans-serif;text-align:center;padding:60px 24px'>"
                + "<h1>🍿 Немає зв'язку з кінозалом</h1>"
                + "<p>Перевір, що на цьому пристрої <b>увімкнено Tailscale</b>, і спробуй ще раз.</p>"
                + "<p style='color:#999;font-size:15px'>" + TextUtils.htmlEncode(why) + "</p>"
                + "<p><a href='" + TextUtils.htmlEncode(page != null ? page : Net.BASE + "/kino") + "' style='display:inline-block;padding:18px 34px;background:#c6ef5f;"
                + "color:#111;border-radius:14px;text-decoration:none;font-weight:700'>Спробувати ще раз</a></p></body></html>";
        web.loadDataWithBaseURL(null, html, "text/html", "utf-8", null);
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        web.saveState(out);
        if (page != null) out.putString("page", page);
    }

    /** Програвач побачив, що вхід закінчився: показати сторінку входу. */
    @Override
    protected void onNewIntent(Intent i) {
        super.onNewIntent(i);
        setIntent(i);
        if (i.getBooleanExtra(EXTRA_RELOGIN, false)) {
            reloadOnResume = false;                              // інакше reload() перебив би завантаження входу
            exitFull();
            pending = null;
            web.loadUrl(Net.BASE + "/kino/login");
        }
    }

    @Override
    protected void onStart() {
        super.onStart();
        shown = true;
    }

    @Override
    protected void onStop() {
        shown = false;
        super.onStop();
    }

    @Override
    protected void onResume() {
        super.onResume();
        web.onResume();
        if (pending != null) {
            web.loadUrl(pending);
            pending = null;
            reloadOnResume = false;
        }
        if (reloadOnResume) {                                    // після перегляду — оновити «продовжити» і галочки
            reloadOnResume = false;
            web.reload();
        }
    }

    @Override
    protected void onPause() {
        web.onPause();
        CookieManager.getInstance().flush();
        super.onPause();
    }

    /** Головна кінозалу (каталог) — звідси «Назад» виходить з програми. */
    private static boolean isHome(String url) {
        if (url == null) return false;
        Uri u = Uri.parse(url);
        String p = u.getPath() == null ? "" : u.getPath();
        return Net.HOST.equals(u.getHost()) && (p.equals("/kino") || p.equals("/kino/")) && u.getQuery() == null;
    }

    /** Сторінки, на які «назад» не повертаємо: вхід (одразу перекидає вперед — «Назад» крутився б по колу). */
    private static boolean skip(String url, String cur) {
        if (url == null || url.startsWith("data:") || url.equals(cur)) return true;
        String p = Uri.parse(url).getPath();
        return p == null || p.startsWith("/kino/login") || p.startsWith("/login") || p.equals("/callback");
    }

    /**
     * «Назад» на пульті: з повноекранного відео — вийти з нього; з головної — вийти з програми (до ТВ);
     * інакше — на попередню справжню сторінку, а якщо такої нема — на головну кінозалу.
     */
    private void goBack() {
        if (fullView != null) { exitFull(); return; }
        // Спершу питаємо сторінку: ТВ-вигляд сайту сам закриває свої вікна/меню (knBack() → true).
        // Старий сайт без knBack → "false"/"null" → як раніше. Відповіді нема за 1 с (зайнята сторінка) — теж як раніше, рівно один раз.
        final boolean[] done = {false};
        Runnable once = () -> {
            if (done[0] || isFinishing()) return;
            done[0] = true;
            navBack();
        };
        backHandler.postDelayed(once, 1000);
        web.evaluateJavascript("!!(window.knBack&&knBack())", v -> {
            if (done[0]) return;
            backHandler.removeCallbacks(once);
            if ("true".equals(v)) done[0] = true;                // сторінка обробила «Назад» сама
            else once.run();
        });
    }

    private final android.os.Handler backHandler = new android.os.Handler(android.os.Looper.getMainLooper());

    /** «Назад» без участі сторінки (як було до 2.1). */
    private void navBack() {
        if (fullView != null) { exitFull(); return; }
        String cur = web.getUrl();
        if (isHome(cur)) { finish(); return; }
        android.webkit.WebBackForwardList h = web.copyBackForwardList();
        for (int i = h.getCurrentIndex() - 1; i >= 0; i--) {
            String url = h.getItemAtIndex(i).getUrl();
            if (!skip(url, cur)) { web.goBackOrForward(i - h.getCurrentIndex()); return; }
        }
        web.loadUrl(Net.BASE + "/kino");
    }

    /**
     * «Назад» на Android до 13 і там, де новий жест не ввімкнено: система кличе це на відпусканні кнопки
     * (пульт ТВ, кнопка телефона). Android 13+ з новим жестом іде через OnBackInvokedCallback вище —
     * androidx.activity тут нема, тож для старих систем інакше ніяк.
     */
    @SuppressLint("GestureBackNavigation")
    @SuppressWarnings("deprecation")
    @Override
    public void onBackPressed() {
        goBack();
    }

    /** Як іде оновлення — у рядок стану на сторінці /kino/app. */
    void updMsg(String text, boolean done) {
        runOnUiThread(() -> web.evaluateJavascript("window.kinoUpd&&kinoUpd("
                + org.json.JSONObject.quote(text) + "," + done + ")", null));
    }

    @Override
    protected void onDestroy() {
        backHandler.removeCallbacksAndMessages(null);
        web.destroy();
        super.onDestroy();
    }

    /** Те, що сайт може викликати зі сторінки. */
    private class Bridge {
        /** Подвійне натискання «Дивитись» відкривало два програвачі — другий падав. Повтор за 1,5 с ігноруємо. */
        private boolean tooSoon() {
            long now = android.os.SystemClock.elapsedRealtime();
            if (now - lastPlay < 1500) return true;
            lastPlay = now;
            return false;
        }

        @JavascriptInterface
        public void play(int iid, int n) {
            runOnUiThread(() -> {
                String cur = web.getUrl();
                if (cur == null || !Net.HOST.equals(Uri.parse(cur).getHost()) || tooSoon()) return;
                reloadOnResume = true;
                startActivity(new Intent(MainActivity.this, PlayerActivity.class)
                        .putExtra(PlayerActivity.EXTRA_IID, iid).putExtra(PlayerActivity.EXTRA_N, n));
            });
        }

        @JavascriptInterface
        public void playSeed(String h, int i) {
            runOnUiThread(() -> {
                String cur = web.getUrl();
                if (cur == null || !Net.HOST.equals(Uri.parse(cur).getHost()) || h == null || !h.matches("[0-9a-f]{40}") || tooSoon()) return;
                startActivity(new Intent(MainActivity.this, PlayerActivity.class)
                        .putExtra(PlayerActivity.EXTRA_SEED, h).putExtra(PlayerActivity.EXTRA_N, i));
            });
        }

        @JavascriptInterface
        public void update() {
            runOnUiThread(() -> {
                String cur = web.getUrl();
                if (cur == null || !Net.HOST.equals(Uri.parse(cur).getHost())) return;
                // Скачує й ставить браузер (системний інсталятор), а не сама програма —
                // так їй не потрібен дозвіл «встановлювати програми», на який свариться Play Захист.
                String apk = Net.BASE + "/tv.apk";
                try {
                    startActivity(new Intent(Intent.ACTION_VIEW, Uri.parse(apk)));
                    updMsg("Браузер скачує файл — відкрий його і натисни «Оновити».", true);
                } catch (android.content.ActivityNotFoundException e) {
                    updMsg("Тут нема браузера. Відкрий Downloader і введи: " + apk, true);
                }
            });
        }

        @JavascriptInterface
        public int version() {
            return BuildConfig.VERSION_CODE;
        }

        @JavascriptInterface
        public boolean isTv() {
            return MainActivity.isTv(MainActivity.this);
        }
    }
}
