package ua.ozu.kinotv;

import android.app.Activity;
import android.net.Uri;
import android.os.Bundle;
import android.os.Handler;
import android.os.Looper;
import android.os.SystemClock;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.view.WindowManager;
import android.widget.Button;
import android.widget.FrameLayout;
import android.widget.Toast;

import androidx.annotation.OptIn;
import androidx.media3.common.C;
import androidx.media3.common.MediaItem;
import androidx.media3.common.MediaMetadata;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.ui.PlayerView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashSet;
import java.util.List;
import java.util.Set;

import okhttp3.Response;
import okhttp3.WebSocket;
import okhttp3.WebSocketListener;

/**
 * Рідний програвач (Media3) + спільний перегляд через той самий WebSocket, що й на сайті.
 * Сервер тримає стан кімнати {playing, pos}; свої дії шлемо туди, чужі — застосовуємо.
 */
@OptIn(markerClass = UnstableApi.class)
public class PlayerActivity extends Activity {
    static final String EXTRA_IID = "iid", EXTRA_N = "n", EXTRA_SEED = "seed";

    private final Handler h = new Handler(Looper.getMainLooper());
    private ExoPlayer player;
    private androidx.media3.session.MediaSession session;
    private PlayerView view;

    private int iid, n;
    private String seed;                   // роздача: hash; грає оригінал файлу, кімната /kino/ws/s/…
    private String me = "";
    private Integer nextN;
    private int nextIid;
    private double resume, dur0;

    // спільний перегляд
    private WebSocket ws;
    private int wsGen, retry;
    private boolean closed, firstState;
    private Room st;                       // останній відомий стан кімнати
    private long rttMs, ignoreUntil, lastSave;
    private final Set<String> who = new HashSet<>();

    private static final class Room {
        final boolean playing;
        final double pos;
        final long recv;

        Room(boolean playing, double pos) {
            this.playing = playing;
            this.pos = pos;
            this.recv = SystemClock.elapsedRealtime();
        }
    }

    @Override
    protected void onCreate(Bundle state) {
        super.onCreate(state);
        getWindow().addFlags(WindowManager.LayoutParams.FLAG_KEEP_SCREEN_ON);
        iid = getIntent().getIntExtra(EXTRA_IID, 0);
        seed = getIntent().getStringExtra(EXTRA_SEED);
        int want = getIntent().getIntExtra(EXTRA_N, -1);

        view = new PlayerView(this);
        view.setKeepContentOnPlayerReset(true);
        view.setShowSubtitleButton(true);
        view.setShowNextButton(false);
        view.setShowPreviousButton(false);
        view.setControllerShowTimeoutMs(4000);
        // Чорне тло всюди: на деяких ТВ (TCL, Android 8) тема світла, і над/під широким кадром світились смуги
        view.setShutterBackgroundColor(Color.BLACK);
        view.setBackgroundColor(Color.BLACK);
        getWindow().setBackgroundDrawable(new android.graphics.drawable.ColorDrawable(Color.BLACK));
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        root.addView(view, new FrameLayout.LayoutParams(-1, -1));
        skip = overlayButton();
        FrameLayout.LayoutParams lp = new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.END);
        int m = dp(48);
        lp.setMargins(m, m, m, dp(96));
        root.addView(skip, lp);
        setContentView(root);
        hideBars();

        mute = overlayButton();
        mute.setText("🔇 Нема звуку?");
        mute.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        mute.setOnClickListener(v -> noSound());
        FrameLayout.LayoutParams mp = new FrameLayout.LayoutParams(-2, -2, Gravity.TOP | Gravity.END);
        mp.setMargins(m, dp(24), dp(24), m);
        root.addView(mute, mp);
        view.setControllerVisibilityListener((PlayerView.ControllerVisibilityListener) vis ->
                mute.setVisibility(vis == View.VISIBLE && !ffFirst ? View.VISIBLE : View.GONE));
        makePlayer();

        if (android.os.Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, () -> {
                        if (skipMode != 0 && !view.isControllerFullyVisible()) {
                            if (skipMode == 1) introDismissed = true; else nextDismissed = true;
                            showSkip(0);
                        } else finish();
                    });
        }
        load(want >= 0 ? want : null);
        h.postDelayed(tick, 1000);
    }

    // ── Програвач і звук ────────────────────────────────────────────────────
    // Звук: спершу вбудований розкодовувач пристрою; не вміє (AC3/E-AC3/DTS на багатьох телефонах) — програмний
    // (FFmpeg) у самій програмі. Кнопка «🔇 Нема звуку?» — коли пристрій каже «вмію», а звуку нема: тоді лише FFmpeg.
    private Button mute;
    private boolean ffFirst;

    private void makePlayer() {
        androidx.media3.exoplayer.DefaultRenderersFactory rf = new androidx.media3.exoplayer.DefaultRenderersFactory(this)
                .setExtensionRendererMode(ffFirst
                        ? androidx.media3.exoplayer.DefaultRenderersFactory.EXTENSION_RENDERER_MODE_PREFER
                        : androidx.media3.exoplayer.DefaultRenderersFactory.EXTENSION_RENDERER_MODE_ON);
        player = new ExoPlayer.Builder(this, rf)
                .setSeekBackIncrementMs(10_000)
                .setSeekForwardIncrementMs(10_000)
                .build();
        player.setTrackSelectionParameters(player.getTrackSelectionParameters().buildUpon()
                .setPreferredAudioLanguages("uk", "en")
                .build());
        player.addListener(listener);
        view.setPlayer(player);
        // кнопки ▶/⏸ у віконці поверх програм і на екрані блокування; пауза звідти йде в кімнату, як з пульта
        session = new androidx.media3.session.MediaSession.Builder(this, player).build();
    }

    private void noSound() {
        if (ffFirst || closed) return;
        MediaItem item = player.getCurrentMediaItem();
        if (item == null) return;
        long p = player.getCurrentPosition();
        boolean play = player.getPlayWhenReady();
        ffFirst = true;
        mute.setVisibility(View.GONE);
        session.release();
        player.release();
        makePlayer();
        ignore(2500);
        player.setMediaItem(item, p);
        player.prepare();
        player.setPlayWhenReady(play);
        toast("🔊 Тепер звук розкодовує сама програма");
        diag("nosound", 1, seed != null ? "seed" : "kino");
    }

    // ── Кнопка поверх відео: «Пропустити заставку» / «Наступна серія» ───────

    private Button skip;
    private int skipMode;                  // 0 — схована, 1 — заставка, 2 — наступна серія
    private double[] intro;                // [від, до] у секундах або null
    private double outro;                  // початок титрів, 0 — невідомо
    private boolean introDismissed, nextDismissed, switching;

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private Button overlayButton() {
        Button b = new Button(this);
        b.setAllCaps(false);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 20);
        b.setTextColor(Color.WHITE);
        b.setPadding(dp(28), dp(14), dp(28), dp(14));
        GradientDrawable idle = new GradientDrawable();
        idle.setCornerRadius(dp(12));
        idle.setColor(0xCC1E1E28);
        idle.setStroke(dp(2), 0x66FFFFFF);
        GradientDrawable focus = new GradientDrawable();
        focus.setCornerRadius(dp(12));
        focus.setColor(0xF2FFFFFF);
        StateListDrawable bg = new StateListDrawable();
        bg.addState(new int[]{android.R.attr.state_focused}, focus);
        bg.addState(new int[]{}, idle);
        b.setBackground(bg);
        b.setOnFocusChangeListener((v, f) -> b.setTextColor(f ? 0xFF111111 : Color.WHITE));
        b.setFocusable(true);
        b.setVisibility(View.GONE);
        b.setOnClickListener(v -> onSkip());
        return b;
    }

    private void onSkip() {
        if (skipMode == 1 && intro != null) {
            introDismissed = true;
            showSkip(0);
            player.seekTo((long) (intro[1] * 1000));     // свій перемот — піде в кімнату як «seek»
        } else if (skipMode == 2) {
            goNext();
        }
    }

    private void goNext() {
        if (nextN == null || switching || closed) return;
        switching = true;
        showSkip(0);
        savePos(true);
        closeWs();
        iid = nextIid;
        load(nextN);
    }

    private void showSkip(int mode) {
        if (mode == skipMode) return;
        skipMode = mode;
        if (mode == 0) {
            if (skip.hasFocus()) view.requestFocus();
            skip.setVisibility(View.GONE);
            return;
        }
        skip.setText(mode == 1 ? "⏭  Пропустити заставку" : "Наступна серія  ➜");
        skip.setVisibility(View.VISIBLE);
        if (!view.isControllerFullyVisible()) skip.requestFocus();
    }

    /** Що показати зараз: заставка — поки вона йде, «наступна» — з титрів (або останні 60 с). */
    private void updateSkip() {
        if (switching || player.getPlaybackState() == Player.STATE_IDLE) { showSkip(0); return; }
        double t = pos();
        long d = player.getDuration();
        double dur = d != C.TIME_UNSET && d > 0 ? d / 1000.0 : dur0;
        if (intro != null && !introDismissed && t >= intro[0] && t < intro[1] - 1) { showSkip(1); return; }
        boolean credits = outro > 0 ? t >= outro - 0.5 : dur > 120 && dur - t <= 60;
        if (nextN != null && !nextDismissed && credits && t > 5) { showSkip(2); return; }
        showSkip(0);
    }

    private void hideBars() {
        view.setSystemUiVisibility(View.SYSTEM_UI_FLAG_FULLSCREEN | View.SYSTEM_UI_FLAG_HIDE_NAVIGATION
                | View.SYSTEM_UI_FLAG_IMMERSIVE_STICKY | View.SYSTEM_UI_FLAG_LAYOUT_STABLE
                | View.SYSTEM_UI_FLAG_LAYOUT_FULLSCREEN | View.SYSTEM_UI_FLAG_LAYOUT_HIDE_NAVIGATION);
    }

    @Override
    public void onWindowFocusChanged(boolean focus) {
        super.onWindowFocusChanged(focus);
        if (focus) hideBars();
    }

    // ── Завантаження серії ──────────────────────────────────────────────────

    private void load(Integer which) {
        String path = seed != null
                ? "/kino/api/seedplay/" + seed + (which != null ? "?i=" + which : "")
                : "/kino/api/play/" + iid + (which != null ? "?n=" + which : "");
        Net.getJson(path, this::start, err -> {
            if (closed) return;
            toast("login".equals(err) ? "Спершу увійди в кінозал" : "Не вийшло: " + err);
            finish();
        });
    }

    private void start(JSONObject j) {
        if (closed) return;
        try {
            n = j.getInt("n");
            me = j.optString("me", "");
            nextN = j.isNull("next") ? null : j.getInt("next");
            nextIid = j.isNull("next_iid") ? iid : j.getInt("next_iid");
            resume = j.optDouble("resume", 0);
            dur0 = j.optDouble("dur", 0);
            JSONArray ia = j.optJSONArray("intro");
            intro = ia != null && ia.length() == 2 && ia.getDouble(1) > ia.getDouble(0)
                    ? new double[]{ia.getDouble(0), ia.getDouble(1)} : null;
            outro = j.isNull("outro") ? 0 : j.optDouble("outro", 0);
            introDismissed = nextDismissed = switching = false;
            showSkip(0);
            String title = j.getString("title");
            String ep = j.optString("episode", "");

            List<MediaItem.SubtitleConfiguration> subs = new ArrayList<>();
            JSONArray sa = j.optJSONArray("subs");
            for (int i = 0; sa != null && i < sa.length(); i++) {
                JSONObject s = sa.getJSONObject(i);
                subs.add(new MediaItem.SubtitleConfiguration.Builder(Uri.parse(s.getString("url")))
                        .setMimeType(MimeTypes.TEXT_VTT)
                        .setLanguage(s.optString("lang", null))
                        .setLabel(s.optString("label", null))
                        .build());
            }
            MediaItem item = new MediaItem.Builder()
                    .setUri(j.getString("src"))
                    // роздача — сам файл (MKV/MP4), тип програвач визначить сам; кінозал — HLS
                    .setMimeType(j.optBoolean("raw") ? null : MimeTypes.APPLICATION_M3U8)
                    .setSubtitleConfigurations(subs)
                    .setMediaMetadata(new MediaMetadata.Builder().setTitle(title).setSubtitle(ep).build())
                    .build();
            ignore(1500);
            player.setMediaItem(item, (long) (resume * 1000));
            player.setPlayWhenReady(false);
            player.prepare();
            toast(ep.isEmpty() ? title : title + " · " + ep);

            st = null;
            firstState = true;
            who.clear();
            connect();
        } catch (Exception e) {
            toast("Дивна відповідь сервера");
            finish();
        }
    }

    // ── Події програвача: свої дії → у кімнату ───────────────────────────────

    private final Player.Listener listener = new Player.Listener() {
        @Override
        public void onPlayWhenReadyChanged(boolean playWhenReady, int reason) {
            if (!playWhenReady) savePos(true);
            if (ignoring() || reason != Player.PLAY_WHEN_READY_CHANGE_REASON_USER_REQUEST) return;
            if (st != null && playWhenReady != st.playing) local(playWhenReady ? "play" : "pause");
        }

        @Override
        public void onPositionDiscontinuity(Player.PositionInfo o, Player.PositionInfo nw, int reason) {
            if (reason != Player.DISCONTINUITY_REASON_SEEK || ignoring() || st == null) return;
            if (Math.abs(pos() - expected()) > 1.5) local("seek");
        }

        @Override
        public void onPlaybackStateChanged(int state) {
            if (state == Player.STATE_BUFFERING && !jumpedRecently() && !ignoring() && player.getPlayWhenReady())
                bufFrom = SystemClock.elapsedRealtime();
            if (state == Player.STATE_READY) {
                if (bufFrom > 0) {
                    double w = (SystemClock.elapsedRealtime() - bufFrom) / 1000.0;
                    if (w > 0.3) diag("stall", w, "buffer");
                }
                bufFrom = 0;
                apply("load");
            }
            if (state == Player.STATE_ENDED) {
                savePos(true);
                if (nextN != null && !switching) {
                    toast("Наступна серія за 5 секунд…");
                    int was = n, wasIid = iid;
                    h.postDelayed(() -> { if (n == was && iid == wasIid) goNext(); }, 5000);
                }
            }
        }

        @Override
        public void onPlayerError(PlaybackException e) {
            toast("Помилка відтворення (" + e.getErrorCodeName() + ") — пробую ще…");
            h.postDelayed(() -> { if (!closed) player.prepare(); }, 3000);
        }
    };

    private double pos() {
        return player.getCurrentPosition() / 1000.0;
    }

    private double expected() {
        if (st == null) return 0;
        return st.pos + (st.playing ? (SystemClock.elapsedRealtime() - st.recv) / 1000.0 : 0);
    }

    private boolean ignoring() {
        return SystemClock.elapsedRealtime() < ignoreUntil;
    }

    private void ignore(long ms) {
        ignoreUntil = SystemClock.elapsedRealtime() + ms;
    }

    // Стрибок, щоб наздогнати інших: поки нове місце вантажиться, спільна позиція тікає вперед,
    // тому стрибаємо з запасом і не женемося знову, доки попередній стрибок не доїхав.
    private long lastJump;
    private double lead = 1;

    private void jump(double t, boolean ahead) {
        long now = SystemClock.elapsedRealtime();
        if (ahead) {
            lead = now - lastJump < 15_000 ? Math.min(lead * 2, 8) : 1;
            t += lead;
        }
        long dur = player.getDuration();
        if (dur != C.TIME_UNSET && dur > 1000) t = Math.min(t, dur / 1000.0 - 1);
        lastJump = now;
        ignore(1500);
        player.seekTo((long) (Math.max(0, t) * 1000));
    }

    private boolean jumpedRecently() {
        return SystemClock.elapsedRealtime() - lastJump < 4000;
    }

    private void local(String type) {
        if (st == null) return;
        boolean playing = "play".equals(type) || (!"pause".equals(type) && st.playing);
        st = new Room(playing, pos());
        send(obj("t", type, "pos", pos()));
    }

    // Розійшлись на кілька секунд — НЕ стрибаємо (стрибок = нове місце вантажиться = картинка на секунду застигає,
    // а після кожного довантаження стрибали знову — фризи йшли ланцюжком), а плавно доганяємо швидкістю 0,9–1,1×.
    // Стрибок — лише коли розійшлись далеко або людина сама перемотала / поставила паузу.
    private static final double FAR = 4.0;

    /** Підігнати програвач під стан кімнати. why — що сталось: play/pause/seek (дія людини), join/leave, load. */
    private void apply(String why) {
        if (st == null || player.getPlaybackState() == Player.STATE_IDLE) return;
        ignore(600);
        double exp = expected();
        boolean act = "play".equals(why) || "pause".equals(why) || "seek".equals(why) || !st.playing;
        if (Math.abs(pos() - exp) > (act ? 1.0 : FAR) && (act || !jumpedRecently())) {
            diag("jump", pos() - exp, why);
            jump(exp + (st.playing ? 1 : 0), false);   // +1 с на довантаження
        }
        if (player.getPlayWhenReady() != st.playing) player.setPlayWhenReady(st.playing);
        if (!st.playing) player.setPlaybackSpeed(1f);
    }

    /** Раз на секунду: плавна підгонка (0,95×/1,05×) або стрибок, і збереження позиції. */
    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            if (closed) return;
            h.postDelayed(this, 1000);
            if (player.isPlaying()) savePos(false);
            updateSkip();
            if (st == null || ws == null || player.getPlaybackState() != Player.STATE_READY) return;
            double d = pos() - expected();
            if (st.playing) {
                if (!player.getPlayWhenReady()) { ignore(600); player.setPlayWhenReady(true); return; }
                if (Math.abs(d) > FAR) {
                    if (jumpedRecently()) return;               // попередній стрибок ще вантажиться
                    player.setPlaybackSpeed(1f);
                    diag("jump", d, "tick");
                    jump(expected(), d < 0);
                }
                else if (Math.abs(d) > 1.0) player.setPlaybackSpeed(d > 0 ? 0.9f : 1.1f);
                else if (Math.abs(d) > 0.3) player.setPlaybackSpeed(d > 0 ? 0.95f : 1.05f);
                else player.setPlaybackSpeed(1f);
            } else {
                if (player.getPlayWhenReady()) { ignore(600); player.setPlayWhenReady(false); }
                if (Math.abs(d) > 0.5 && !jumpedRecently()) jump(expected(), false);
            }
        }
    };

    private void savePos(boolean force) {
        long d = player.getDuration();
        double dur = d != C.TIME_UNSET && d > 0 ? d / 1000.0 : dur0;
        double p = pos();
        if (seed != null || dur <= 0 || p < 5) return;     // роздачі не в історії
        long now = SystemClock.elapsedRealtime();
        if (!force && now - lastSave < 15_000) return;
        lastSave = now;
        Net.postJson("/kino/api/pos", obj("iid", iid, "n", n, "pos", Math.min(p, dur), "dur", dur));
    }

    // ── WebSocket кімнати ───────────────────────────────────────────────────

    private void connect() {
        if (closed) return;
        int gen = ++wsGen;
        String url = Net.BASE.replaceFirst("^http", "ws")
                + (seed != null ? "/kino/ws/s/" + seed + "/" + n : "/kino/ws/" + iid + "/" + n);
        ws = Net.HTTP.newWebSocket(Net.req("").url(url).build(), new WebSocketListener() {
            @Override
            public void onOpen(WebSocket s, Response r) {
                h.post(() -> {
                    if (gen != wsGen) return;
                    retry = 0;
                    send(obj("t", "hello", "pos", pos() > 1 ? pos() : resume));
                    ping();
                    h.removeCallbacks(pinger);
                    h.postDelayed(pinger, 10_000);
                });
            }

            @Override
            public void onMessage(WebSocket s, String text) {
                h.post(() -> { if (gen == wsGen) onMsg(text); });
            }

            @Override
            public void onClosed(WebSocket s, int code, String reason) {
                h.post(() -> dropped(gen, code));
            }

            @Override
            public void onFailure(WebSocket s, Throwable t, Response r) {
                int code = r != null ? r.code() : 0;
                h.post(() -> dropped(gen, code == 403 ? 4403 : 0));
            }
        });
    }

    private void ping() {
        send(obj("t", "ping", "c", SystemClock.elapsedRealtime()));
    }

    private final Runnable pinger = new Runnable() {
        @Override
        public void run() {
            if (closed) return;
            ping();
            h.postDelayed(this, 10_000);
        }
    };

    private void dropped(int gen, int code) {
        if (gen != wsGen || closed) return;
        h.removeCallbacks(pinger);
        ws = null;
        st = null;
        player.setPlaybackSpeed(1f);
        if (code == 4403) {
            toast("Спільний перегляд недоступний — дивишся сам(-а)");
            if (!player.getPlayWhenReady()) player.play();
            return;
        }
        retry = Math.min(retry + 1, 6);
        h.postDelayed(() -> { if (gen == wsGen && !closed) connect(); }, 1000L * retry);
    }

    private void closeWs() {
        wsGen++;
        if (ws != null) ws.close(1000, "bye");
        ws = null;
        st = null;
    }

    private static JSONObject obj(Object... kv) {
        JSONObject o = new JSONObject();
        try {
            for (int i = 0; i + 1 < kv.length; i += 2) o.put((String) kv[i], kv[i + 1]);
        } catch (org.json.JSONException ignored) {
        }
        return o;
    }

    private void send(JSONObject o) {
        if (ws != null) ws.send(o.toString());
    }

    private void onMsg(String text) {
        JSONObject d;
        try {
            d = new JSONObject(text);
        } catch (Exception e) {
            return;
        }
        String t = d.optString("t");
        if ("pong".equals(t)) {
            rttMs = SystemClock.elapsedRealtime() - d.optLong("c");
            return;
        }
        if (!"state".equals(t)) return;
        boolean playing = d.optBoolean("playing");
        st = new Room(playing, d.optDouble("pos") + (playing ? rttMs / 2000.0 : 0));

        JSONArray list = d.optJSONArray("who");
        Set<String> now = new HashSet<>();
        for (int i = 0; list != null && i < list.length(); i++) {
            JSONObject p = list.optJSONObject(i);
            if (p == null) continue;
            String id = p.optString("id");
            now.add(id);
            if (!firstState && !who.contains(id) && !id.equals(me)) toast("👋 " + p.optString("name") + " приєднується");
        }
        String why = d.optString("why"), by = d.optString("by");
        if (!firstState && ("join".equals(why) || "leave".equals(why))) {
            for (String id : who) if (!now.contains(id)) { toast("🚪 Хтось вийшов"); break; }
        } else if (!by.isEmpty() && !"0".equals(by) && !by.equals(me)) {
            String name = d.optString("byName");
            if ("pause".equals(why)) toast("⏸ " + name + " — пауза");
            else if ("play".equals(why)) toast("▶ " + name + " — далі");
            else if ("seek".equals(why)) toast("⏩ " + name + " перемотує");
        }
        who.clear();
        who.addAll(now);

        if (firstState) {
            firstState = false;
            if (now.size() <= 1 && !playing) {                   // у кімнаті сам — просто стартуємо
                st = new Room(true, st.pos);
                send(obj("t", "play", "pos", st.pos));
            } else if (now.size() > 1) {
                toast("👥 Дивишся разом з іншими: " + (now.size() - 1));
            }
        }
        apply(why);
    }

    // ── Діагностика: коли чекали завантаження або стрибали — у журнал сайту ───

    private long bufFrom, lastDiag;

    private void diag(String kind, double val, String why) {
        long now = SystemClock.elapsedRealtime();
        if (ws == null || now - lastDiag < 2000) return;
        lastDiag = now;
        send(obj("t", "diag", "k", kind, "v", Math.round(val * 10) / 10.0,
                "w", why == null ? "" : why, "pos", Math.round(pos())));
    }

    // ── Віконце поверх інших програм (телефон) ─────────────────────────────

    private boolean pipAllowed() {
        return android.os.Build.VERSION.SDK_INT >= 26
                && getPackageManager().hasSystemFeature(android.content.pm.PackageManager.FEATURE_PICTURE_IN_PICTURE)
                && !getPackageManager().hasSystemFeature(android.content.pm.PackageManager.FEATURE_LEANBACK);  // ТВ — ні
    }

    private void enterPip() {
        if (!pipAllowed() || closed) return;
        try {
            androidx.media3.common.VideoSize vs = player.getVideoSize();
            int w = vs.width > 0 ? vs.width : 16, hh = vs.height > 0 ? vs.height : 9;
            // Android дозволяє пропорції лише від 1:2,39 до 2,39:1
            double r = Math.max(1 / 2.39, Math.min(2.39, (double) w / hh));
            android.app.PictureInPictureParams.Builder b = new android.app.PictureInPictureParams.Builder()
                    .setAspectRatio(new android.util.Rational((int) Math.round(r * 1000), 1000));
            enterPictureInPictureMode(b.build());
        } catch (Exception e) {
            toast("Віконце не відкрилось");
        }
    }

    @Override
    protected void onUserLeaveHint() {                           // «Додому», коли відео йде → у віконце
        super.onUserLeaveHint();
        if (player != null && player.isPlaying()) enterPip();
    }

    @Override
    public void onPictureInPictureModeChanged(boolean inPip, android.content.res.Configuration c) {
        super.onPictureInPictureModeChanged(inPip, c);
        view.setUseController(!inPip);                           // у віконці — лише відео й субтитри
        if (inPip) { view.hideController(); showSkip(0); }
    }

    // ── Пульт ───────────────────────────────────────────────────────────────

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        int k = e.getKeyCode();
        if (k == KeyEvent.KEYCODE_MEDIA_NEXT) {                  // кнопка ⏭ на пульті
            if (e.getAction() == KeyEvent.ACTION_DOWN && nextN != null) goNext();
            return true;
        }
        if (skipMode != 0 && !view.isControllerFullyVisible()) {
            // кнопка поверх відео: OK — натиснути, «Назад» — сховати до кінця серії
            if (k == KeyEvent.KEYCODE_DPAD_CENTER || k == KeyEvent.KEYCODE_ENTER) {
                if (e.getAction() == KeyEvent.ACTION_UP) onSkip();
                return true;
            }
            if (k == KeyEvent.KEYCODE_BACK) {
                if (e.getAction() == KeyEvent.ACTION_UP) {
                    if (skipMode == 1) introDismissed = true; else nextDismissed = true;
                    showSkip(0);
                }
                return true;
            }
        }
        if (e.getAction() == KeyEvent.ACTION_DOWN && !view.isControllerFullyVisible()) {
            switch (e.getKeyCode()) {
                case KeyEvent.KEYCODE_DPAD_LEFT:
                    player.seekBack();
                    view.showController();
                    return true;
                case KeyEvent.KEYCODE_DPAD_RIGHT:
                    player.seekForward();
                    view.showController();
                    return true;
                case KeyEvent.KEYCODE_DPAD_CENTER:
                case KeyEvent.KEYCODE_ENTER:
                    if (player.getPlayWhenReady()) player.pause(); else player.play();
                    view.showController();
                    return true;
                default:
                    break;
            }
        }
        return view.dispatchKeyEvent(e) || super.dispatchKeyEvent(e);
    }

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    @Override
    protected void onStop() {
        super.onStop();
        if (!closed) {                                           // вийшли з програвача — не ставимо паузу іншим
            savePos(true);
            closed = true;
            h.removeCallbacksAndMessages(null);
            closeWs();
            if (session != null) session.release();
            player.release();
            finish();
        }
    }
}
