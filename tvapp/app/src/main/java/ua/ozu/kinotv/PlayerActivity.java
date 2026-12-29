package ua.ozu.kinotv;

import android.annotation.SuppressLint;
import android.app.Activity;
import android.content.Intent;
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
import android.widget.ImageButton;
import android.widget.LinearLayout;
import android.widget.TextView;
import android.widget.Toast;

import androidx.annotation.OptIn;
import androidx.media3.common.C;
import androidx.media3.common.Format;
import androidx.media3.common.ForwardingPlayer;
import androidx.media3.common.MediaItem;
import androidx.media3.common.MediaMetadata;
import androidx.media3.common.MimeTypes;
import androidx.media3.common.PlaybackException;
import androidx.media3.common.Player;
import androidx.media3.common.TrackSelectionOverride;
import androidx.media3.common.Tracks;
import androidx.media3.common.util.UnstableApi;
import androidx.media3.datasource.HttpDataSource;
import androidx.media3.exoplayer.ExoPlaybackException;
import androidx.media3.exoplayer.ExoPlayer;
import androidx.media3.ui.AspectRatioFrameLayout;
import androidx.media3.ui.PlayerView;

import org.json.JSONArray;
import org.json.JSONObject;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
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
    private static final long SEEK_BACK_MS = 5_000, SEEK_FWD_MS = 15_000;   // крок перемотки: назад і вперед
    private static final int BUFFER_AHEAD_MS = 180_000;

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
    private String src;                    // посилання на потік (з токеном) — його ж відкриває VLC
    private String lan = "";               // локальна адреса, з якої зараз вантажиться відео ("" — звичайна)
    private Double keepAt;                 // після оновлення посилання — продовжити звідси, а не з «resume»

    // спільний перегляд
    private WebSocket ws;
    private int wsGen, retry;
    private boolean closed, firstState;
    private boolean open;                  // з'єднання відкрилось і «hello» вже пішов — можна пінгувати
    private boolean followEpisodes, isSeries;
    private boolean solo;                  // «Сам(-а)»: своя окрема кімната (?solo=1) — інші тебе не бачать і не чіпають
    private boolean keepPlay;              // зайшли наново кнопкою: пауза лишається паузою, а не стартує сама
    private boolean restored;              // програвач відновила система після того, як убила програму
    private Room st;                       // останній відомий стан кімнати
    private long rttMs, ignoreUntil, lastSave;
    private final Set<String> who = new HashSet<>();
    private final Map<String, String> names = new HashMap<>();   // id → ім'я, щоб сказати, хто саме вийшов

    // Свої дії → у кімнату. Кожен програмний ▶/⏸ і стрибок — лише через setPlaying()/seek(): вони ставлять позначку,
    // а слухач плеєра її з'їдає. Усе непозначене — людина (пульт, панель, віконце, екран блокування) і йде в кімнату
    // завжди, хай би скільки минуло після чужої дії. Чужі стани застосовуємо лише з позначкою — тож луни нема.
    private int ownPlays, ownPauses, ownSeeks;
    private final Echo echo = new Echo();
    // Утримання ⏪ — десятки стрибків, а сервер приймає 20 дій за 5 с: у кімнату шлемо перемотку, коли клацання стихло
    private static final long SEEK_SEND_MS = 250;
    private boolean seekWaiting;                                 // перемотка ще не пішла в кімнату
    private final Runnable sendSeek = this::flushSeek;

    private static final class Room {
        final boolean playing;
        final double pos;
        final double hold;                 // скільки секунд від отримання годинник кімнати ще стоїть на pos (<0 — уже йде)
        final double rate;                 // спільна швидкість кімнати (0,5–2), 1 за замовчуванням
        final long recv;

        Room(boolean playing, double pos) {
            this(playing, pos, 0, 1);
        }

        Room(boolean playing, double pos, double hold, double rate) {
            this.playing = playing;
            this.pos = pos;
            this.hold = hold;
            this.rate = rate > 0 ? rate : 1;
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
        // система вбила програму у фоні: та серія, на якій були (а не з якої починали), і на паузі, а не з гуком
        if (state != null && state.containsKey("n")) {
            iid = state.getInt("iid", iid);
            want = state.getInt("n", want);
            restored = true;
        }
        followEpisodes = getPreferences(MODE_PRIVATE).getBoolean("follow_episodes", true);
        solo = getPreferences(MODE_PRIVATE).getBoolean("solo", false);

        view = new PlayerView(this);
        view.setKeepContentOnPlayerReset(true);
        view.setShowNextButton(false);
        view.setShowPreviousButton(false);
        view.setControllerShowTimeoutMs(PANEL_TIMEOUT_MS);
        view.setControllerAnimationEnabled(false);               // панель з'являється й зникає цілою, без «лише смуга»
        // Чорне тло всюди: на деяких ТВ (TCL, Android 8) тема світла, і над/під широким кадром світились смуги
        view.setShutterBackgroundColor(Color.BLACK);
        view.setBackgroundColor(Color.BLACK);
        getWindow().setBackgroundDrawable(new android.graphics.drawable.ColorDrawable(Color.BLACK));
        FrameLayout root = new FrameLayout(this);
        root.setBackgroundColor(Color.BLACK);
        root.addView(view, new FrameLayout.LayoutParams(-1, -1));
        skip = skipButton();
        root.addView(skip, new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.START));
        card = new SpeedCard(this);
        root.addView(card.box, new FrameLayout.LayoutParams(-2, -2, Gravity.BOTTOM | Gravity.START));
        androidx.media3.exoplayer.upstream.DefaultBandwidthMeter.getSingletonInstance(this).addEventListener(h, meter);
        setContentView(root);
        hideBars();
        setupPanel();
        menu = new PlayerMenu(this, this::closeMenu);
        root.addView(menu.layer, new FrameLayout.LayoutParams(-1, -1));
        setupInsets(root);
        view.setControllerVisibilityListener((PlayerView.ControllerVisibilityListener) vis -> {
            if (vis != View.VISIBLE) closeMenu();
            placeSkip(vis == View.VISIBLE);
            view.post(this::liftSubtitles);
            if (vis == View.VISIBLE) shownAt = SystemClock.elapsedRealtime();
            else if (card.shown()) card.focus();
            else focusSkip();                                    // панель сховалась — фокус на кнопку поверх відео
        });
        root.addView(problemPanel(), new FrameLayout.LayoutParams(-2, -2, Gravity.CENTER));
        makePlayer();

        if (android.os.Build.VERSION.SDK_INT >= 33) {
            getOnBackInvokedDispatcher().registerOnBackInvokedCallback(
                    android.window.OnBackInvokedDispatcher.PRIORITY_DEFAULT, this::goBack);
        }
        load(want >= 0 ? want : null);
        h.postDelayed(tick, 1000);
    }

    // ── Програвач і звук ────────────────────────────────────────────────────
    // Звук: спершу вбудований розкодовувач пристрою; не вміє (AC3/E-AC3/DTS на багатьох телефонах) — програмний
    // (FFmpeg) у самій програмі. Рядок «Нема звуку?» в меню ⚙ — коли пристрій каже «вмію», а звуку нема: тоді лише FFmpeg.
    private boolean ffFirst;
    private final SlowGuard guard = new SlowGuard();

    // ── Панель керування й меню ─────────────────────────────────────────────
    // Панель — res/layout/exo_player_control_view.xml (показ, сховання й медіаклавіші — Media3).
    // Меню ⚙, субтитрів і озвучки — наші (PlayerMenu), поки відкрите — панель не ховається.

    private static final int PANEL_TIMEOUT_MS = 4000;
    private static final int PANEL_DP = 124;                     // висота нижньої панелі разом з відступом

    private PlayerMenu menu;
    private int menuKind;                  // 0 — закрите, 1 — ⚙, 2 — субтитри, 3 — озвучка
    private View menuOpener;
    private ImageButton playSmall, ccButton, audioButton, gearButton;
    private TextView together, alone, titleView;
    private View thumb;
    private int insetL, insetT, insetR, insetB;                  // вирізи камери

    private void setupPanel() {
        playSmall = view.findViewById(R.id.kino_play);
        ccButton = view.findViewById(R.id.kino_cc);
        audioButton = view.findViewById(R.id.kino_audio);
        gearButton = view.findViewById(R.id.kino_gear);
        together = view.findViewById(R.id.kino_together);
        alone = view.findViewById(R.id.kino_solo);
        titleView = view.findViewById(R.id.kino_title);
        thumb = view.findViewById(R.id.kino_thumb);
        playSmall.setOnClickListener(v -> androidx.media3.common.util.Util.handlePlayPauseButtonAction(player));
        ccButton.setOnClickListener(v -> openMenu(2, v));
        audioButton.setOnClickListener(v -> openMenu(3, v));
        gearButton.setOnClickListener(v -> openMenu(1, v));
        together.setOnClickListener(v -> { if (solo) toggleSolo(); });
        alone.setOnClickListener(v -> { if (!solo) toggleSolo(); });
        updateRoomToggle(false);
    }

    private void updateRoomToggle(boolean animate) {
        together.setSelected(!solo);
        alone.setSelected(solo);
        together.setTextColor(solo ? Color.WHITE : 0xFF111111);
        alone.setTextColor(solo ? 0xFF111111 : Color.WHITE);
        float x = solo ? dp(84) : 0;                             // ширина сегмента з layout
        thumb.animate().cancel();
        if (animate) thumb.animate().translationX(x).setDuration(160).start();
        else thumb.setTranslationX(x);
    }

    private void updatePlayButton() {
        boolean play = androidx.media3.common.util.Util.shouldShowPlayButton(player);
        playSmall.setImageResource(play ? R.drawable.ic_kino_play : R.drawable.ic_kino_pause);
        playSmall.setContentDescription(play ? "Відтворити" : "Пауза");
    }

    private void openMenu(int kind, View opener) {
        if (closed || problem) return;
        menuKind = kind;
        menuOpener = opener;
        view.setControllerShowTimeoutMs(0);                      // поки меню відкрите, панель не ховається
        applySkip();
        fillMenu(-1);
    }

    /** Закрити меню; фокус — назад на кнопку, що його відкрила. */
    private void closeMenu() {
        if (menuKind == 0) return;
        menuKind = 0;
        boolean had = menu.focused() >= 0;
        menu.close();
        view.setControllerShowTimeoutMs(PANEL_TIMEOUT_MS);
        shownAt = SystemClock.elapsedRealtime();
        applySkip();
        if (had && view.isControllerFullyVisible()) menuOpener.requestFocus();
    }

    /** focus — рядок із фокусом; -1 — обраний (або перший). */
    private void fillMenu(int focus) {
        List<PlayerMenu.Row> rows = new ArrayList<>();
        if (menuKind == 1) settingsRows(rows);
        else trackRows(rows, menuKind == 2 ? C.TRACK_TYPE_TEXT : C.TRACK_TYPE_AUDIO);
        if (focus < 0) {
            focus = 0;
            for (int i = 0; i < rows.size(); i++) if (rows.get(i).checked) focus = i;
        }
        menu.show(rows, focus);
    }

    /** Значення в меню ⚙ змінилось (швидкість із кімнати тощо) — перемалювати, фокус на місці. */
    private void refreshSettings() {
        if (menuKind == 1) fillMenu(Math.max(0, menu.focused()));
    }

    private void settingsRows(List<PlayerMenu.Row> rows) {
        if (seed == null && isSeries) {
            String hint = "Хтось перемкне серію — перемкнеться й у тебе"
                    + (solo ? "\nДіє в режимі «Разом»" : "");
            rows.add(new PlayerMenu.Row("Переходити разом", hint, followEpisodes ? "Увімкнено" : "Вимкнено", false,
                    this::toggleFollow));
        }
        if (seed == null)
            rows.add(new PlayerMenu.Row(st != null && !solo ? "Швидкість (для всіх)" : "Швидкість", null, rateText(base()) + " ›", false, () -> {
                closeMenu();
                showSpeedMenu();
            }));
        boolean zoom = view.getResizeMode() == AspectRatioFrameLayout.RESIZE_MODE_ZOOM;
        rows.add(new PlayerMenu.Row("Масштаб", "Без чорних смуг краї кадру обрізаються", zoom ? "Без чорних смуг" : "Увесь кадр", false, () -> {
            view.setResizeMode(zoom ? AspectRatioFrameLayout.RESIZE_MODE_FIT : AspectRatioFrameLayout.RESIZE_MODE_ZOOM);
            view.post(this::liftSubtitles);
            refreshSettings();
        }));
        if (seed == null) rows.add(speedRow());
        if (!ffFirst)
            rows.add(new PlayerMenu.Row("Нема звуку?", "Спробувати інший спосіб відтворення звуку", null, false, () -> {
                closeMenu();
                noSound();
            }));
    }

    private void toggleFollow() {
        followEpisodes = !followEpisodes;
        getPreferences(MODE_PRIVATE).edit().putBoolean("follow_episodes", followEpisodes).apply();
        refreshSettings();
        // ще з'єднуємось — не шлемо: вибір піде в «hello», а раніше за нього сервер прийняв би це за привітання
        if (open) send(obj("t", "follow_episodes", "enabled", followEpisodes));
    }

    /** Доріжки субтитрів чи озвучки; вибір — так само, як у меню Media3. */
    private void trackRows(List<PlayerMenu.Row> rows, int type) {
        androidx.media3.ui.TrackNameProvider names = new androidx.media3.ui.DefaultTrackNameProvider(getResources());
        boolean any = false;
        for (Tracks.Group g : player.getCurrentTracks().getGroups()) {
            if (g.getType() != type) continue;
            for (int i = 0; i < g.length; i++) {
                if (!g.isTrackSupported(i)) continue;
                Format f = g.getTrackFormat(i);
                if ((f.selectionFlags & C.SELECTION_FLAG_FORCED) != 0 && type == C.TRACK_TYPE_TEXT) continue;
                boolean sel = g.isTrackSelected(i);
                any |= sel;
                final int index = i;
                // назва з сервера («Дубляж…») корисніша за саму мову: кілька озвучок однією мовою інакше не відрізнити
                String name = f.label != null && !f.label.isEmpty() ? f.label : names.getTrackName(f);
                rows.add(new PlayerMenu.Row(name, null, null, sel, () -> {
                    player.setTrackSelectionParameters(player.getTrackSelectionParameters().buildUpon()
                            .setOverrideForType(new TrackSelectionOverride(g.getMediaTrackGroup(), index))
                            .setTrackTypeDisabled(type, false)
                            .build());
                    closeMenu();
                }));
            }
        }
        if (type == C.TRACK_TYPE_TEXT) {
            rows.add(0, new PlayerMenu.Row("Без субтитрів", null, null, !any, () -> {
                player.setTrackSelectionParameters(player.getTrackSelectionParameters().buildUpon()
                        .clearOverridesOfType(C.TRACK_TYPE_TEXT)
                        .setIgnoredTextSelectionFlags(~C.SELECTION_FLAG_FORCED)
                        .setPreferredTextLanguage(null)
                        .setPreferredTextRoleFlags(0)
                        .build());
                closeMenu();
            }));
        } else if (rows.isEmpty()) {
            rows.add(new PlayerMenu.Row("Озвучка ще вантажиться…", null, null, false, this::closeMenu));
        }
    }

    /** Субтитри лишаються на екрані: вище відкритої панелі, а в «Заповнити» — ще й вище обрізаного краю кадру. */
    private void liftSubtitles() {
        View frame = view.findViewById(androidx.media3.ui.R.id.exo_content_frame);
        androidx.media3.ui.SubtitleView sub = view.getSubtitleView();
        if (frame == null || sub == null || frame.getHeight() == 0) return;
        int cut = Math.max(0, (frame.getHeight() - view.getHeight()) / 2);       // скільки кадру за нижнім краєм
        int gap = Math.max(0, (view.getHeight() - frame.getHeight()) / 2);       // чорна смуга під кадром уже віднімає своє
        int panel = view.isControllerFullyVisible() ? Math.max(0, dp(PANEL_DP) + insetB - gap) : 0;
        // відступом самого шару: рядки з VTT мають власну позицію, і bottomPaddingFraction на них не діє
        sub.setPadding(0, 0, 0, cut + panel);
    }

    /** Панель, меню й кнопка поверх відео — подалі від вирізу камери; саме відео — на весь екран. */
    private void setupInsets(FrameLayout root) {
        root.setOnApplyWindowInsetsListener((v, in) -> {
            if (android.os.Build.VERSION.SDK_INT >= 28 && in.getDisplayCutout() != null) {
                android.view.DisplayCutout c = in.getDisplayCutout();
                insetL = c.getSafeInsetLeft();
                insetT = c.getSafeInsetTop();
                insetR = c.getSafeInsetRight();
                insetB = c.getSafeInsetBottom();
            } else insetL = insetT = insetR = insetB = 0;
            applyInsets();
            return in;
        });
        applyInsets();
    }

    private void applyInsets() {
        View controller = view.findViewById(androidx.media3.ui.R.id.exo_controller);
        if (controller != null) controller.setPadding(insetL, insetT, insetR, insetB);
        menu.margins(dp(8) + insetT, dp(12) + insetR, dp(PANEL_DP + 4) + insetB);
        placeSkip(view.isControllerFullyVisible());
    }

    /** Кнопка поверх відео — внизу зліва: з панеллю — над нею. */
    private void placeSkip(boolean panel) {
        FrameLayout.LayoutParams p = (FrameLayout.LayoutParams) skip.getLayoutParams();
        p.setMargins(dp(19) + insetL, 0, 0, dp(panel ? PANEL_DP + 2 : 32) + insetB);
        skip.setLayoutParams(p);
        FrameLayout.LayoutParams c = (FrameLayout.LayoutParams) card.box.getLayoutParams();
        c.setMargins(dp(19) + insetL, 0, dp(19) + insetR, dp(panel ? PANEL_DP + 2 : 32) + insetB);
        card.box.setLayoutParams(c);
    }

    /** Видимість кнопки поверх відео (під меню — схована) і куди з неї та на неї ходить пульт. */
    private void applySkip() {
        boolean show = skipMode != 0 && menuKind == 0 && !inPip() && !card.shown();
        skip.setVisibility(show ? View.VISIBLE : View.GONE);
        view.findViewById(androidx.media3.ui.R.id.exo_progress)
                .setNextFocusUpId(show ? skip.getId() : card.shown() ? card.keepId() : androidx.media3.ui.R.id.exo_play_pause);
        view.findViewById(androidx.media3.ui.R.id.exo_rew_with_amount)
                .setNextFocusDownId(show ? skip.getId() : androidx.media3.ui.R.id.exo_progress);
    }

    /**
     * «Разом» ↔ «Сам(-а)», вибір запам'ятовується. Нове з'єднання з чистого аркуша: своє місце й пауза лишаються,
     * а повернення в «Разом» — звичайний вхід у кімнату, нікого не смикає.
     */
    private void toggleSolo() {
        flushSeek();                                             // щойно перемотане — ще в стару кімнату
        solo = !solo;
        getPreferences(MODE_PRIVATE).edit().putBoolean("solo", solo).apply();
        updateRoomToggle(true);
        toast(solo ? "👤 Тепер пауза й перемотка лише твої" : "👥 Пауза й перемотка знову спільні");
        // ще вантажиться (перший запуск, інша серія, свіже посилання) — start() зайде вже з новим вибором
        if (switching || reloading || player.getMediaItemCount() == 0) return;
        if (!firstState) keepPlay = true;
        resume = pos();                                          // у «hello» піде саме це місце, навіть 0:00
        joinRoom();
        localRate = 1;                                           // швидкість кімнати лишається в кімнаті
        speed(1f);
    }

    private void makePlayer() {
        androidx.media3.exoplayer.DefaultRenderersFactory rf = new androidx.media3.exoplayer.DefaultRenderersFactory(this)
                .setExtensionRendererMode(ffFirst
                        ? androidx.media3.exoplayer.DefaultRenderersFactory.EXTENSION_RENDERER_MODE_PREFER
                        : androidx.media3.exoplayer.DefaultRenderersFactory.EXTENSION_RENDERER_MODE_ON)
                // вбудований розкодовувач не запустився (слабкий ТВ, HEVC/HDR) — пробувати наступний, а не падати
                .setEnableDecoderFallback(true);
        ExoPlayer.Builder builder = new ExoPlayer.Builder(this, rf)
                .setSeekBackIncrementMs(SEEK_BACK_MS)
                .setSeekForwardIncrementMs(SEEK_FWD_MS)
                // шматки HLS — через сторожа «завмерлого» з'єднання (SlowGuard), решта — як стандартно
                .setMediaSourceFactory(new androidx.media3.exoplayer.source.DefaultMediaSourceFactory(this)
                        .setDataSourceFactory(guard.sources(new androidx.media3.datasource.DefaultDataSource.Factory(this)))
                        .setLoadErrorHandlingPolicy(guard.errorPolicy()));
        // Запас наперед — до 3 хв замість 50 с, щоб короткі просадки інтернету не зупиняли фільм. Межа памʼяті в байтах
        // стандартна, але тепер і звичайний 1080p доходить до неї, тож памʼяті йде більше, ніж раніше.
        // (4K і так доходив до цієї межі). На слабких пристроях (купа менша за 192 МБ) лишаємо стандартний запас
        if (Runtime.getRuntime().maxMemory() >= 192L * 1024 * 1024)
            builder.setLoadControl(new androidx.media3.exoplayer.DefaultLoadControl.Builder()
                    .setBufferDurationsMs(BUFFER_AHEAD_MS, BUFFER_AHEAD_MS,
                            androidx.media3.exoplayer.DefaultLoadControl.DEFAULT_BUFFER_FOR_PLAYBACK_MS,
                            androidx.media3.exoplayer.DefaultLoadControl.DEFAULT_BUFFER_FOR_PLAYBACK_AFTER_REBUFFER_MS)
                    .build());
        player = builder.build();
        player.setTrackSelectionParameters(player.getTrackSelectionParameters().buildUpon()
                .setPreferredAudioLanguages("uk", "en")
                .build());
        player.addListener(listener);
        prevState = Player.STATE_IDLE;
        updatePlayButton();
        ownPlays = ownPauses = ownSeeks = 0;                     // подій старого програвача вже не буде
        speedSet = 1f;
        if (base() != 1f) speed(base());                         // новий програвач (після «Нема звуку?») — та сама швидкість
        view.setPlayer(player);
        // кнопки ▶/⏸ у віконці поверх програм і на екрані блокування; пауза звідти йде в кімнату, як з пульта
        // id — унікальний: два програвачі одночасно (подвійне «Дивитись», «Нема звуку?») з однаковим id падали
        session = new androidx.media3.session.MediaSession.Builder(this, noRestart(player))
                .setId("kino-" + SystemClock.uptimeMillis() + "-" + System.identityHashCode(player))
                .build();
    }

    /** Кнопки з віконця, екрана блокування чи гарнітури. «Попередня» — крок назад, а не 0:00 (туди пішла б уся кімната).
     *  Із заблокованим екраном своє місце стоїть, а інші дивляться далі — тоді крок рахуємо від місця кімнати. */
    private Player noRestart(Player p) {
        return new ForwardingPlayer(p) {
            @Override
            public void seekToPrevious() {
                seekBack();
            }

            @Override
            public void seekToPreviousMediaItem() {
                seekBack();
            }

            @Override
            public void seekBack() {
                if (bg && roomShared && st != null) seekTo(Math.max(0, (long) (expected() * 1000) - getSeekBackIncrement()));
                else super.seekBack();
            }

            @Override
            public void seekForward() {
                if (bg && roomShared && st != null) seekTo((long) (expected() * 1000) + getSeekForwardIncrement());
                else super.seekForward();
            }
        };
    }

    private void setPlaying(boolean play) {
        if (player.getPlayWhenReady() == play) return;           // події не буде — і позначати нічого
        if (play) ownPlays++; else ownPauses++;
        player.setPlayWhenReady(play);
    }

    private void seek(long ms) {
        ownSeeks++;
        player.seekTo(ms);
    }

    private void noSound() {
        if (ffFirst || closed) return;
        MediaItem item = player.getCurrentMediaItem();
        if (item == null) return;
        long p = player.getCurrentPosition();
        boolean play = player.getPlayWhenReady();
        ffFirst = true;
        closeMenu();
        session.release();
        player.release();
        makePlayer();
        ignore(2500);
        player.setMediaItem(item, p);
        player.prepare();
        setPlaying(play);
        toast("🔊 Увімкнено інший спосіб відтворення звуку");
        diag("nosound", 1, seed != null ? "seed" : "kino");
    }

    // ── Кнопка поверх відео: «Пропустити заставку» / «Наступна серія» ───────

    private Button skip;
    private int skipMode;                  // 0 — схована, 1 — заставка, 2 — наступна серія
    private double[] intro;                // [від, до] у секундах або null
    private double outro;                  // початок титрів, 0 — невідомо
    private boolean introDismissed, nextDismissed, switching, sharedNext, roomShared, autoNextRejected;

    private int dp(int v) {
        return Math.round(v * getResources().getDisplayMetrics().density);
    }

    private Button skipButton() {
        Button b = new Button(this);
        b.setId(View.generateViewId());
        b.setAllCaps(false);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 17);
        b.setTypeface(android.graphics.Typeface.DEFAULT_BOLD);
        b.setTextColor(0xFF111111);
        b.setBackgroundResource(R.drawable.bg_kino_skip);
        b.setStateListAnimator(null);
        b.setMinHeight(dp(58));
        b.setPadding(dp(25), dp(10), dp(25), dp(10));
        b.setFocusable(true);
        b.setVisibility(View.GONE);
        b.setNextFocusUpId(androidx.media3.ui.R.id.exo_play_pause);
        b.setNextFocusDownId(androidx.media3.ui.R.id.exo_progress);
        b.setOnClickListener(v -> onSkip());
        return b;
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
        return b;
    }

    private void onSkip() {
        if (skipMode == 1 && intro != null) {
            introDismissed = true;
            showSkip(0);
            // у кімнату шлемо самі: перемотка заставки буває меншою за поріг 1,5 с у слухачі
            ignore(1500);
            if (!player.getPlayWhenReady()) {                    // на паузі: спершу ▶, щоб відлуння перемоту вже несло playing
                setPlaying(true);
                local("play");
            }
            seek((long) (intro[1] * 1000));
            local("seek");
            flushSeek();                                         // одна дія — не чекаємо
        } else if (skipMode == 2) {
            goNext();
        }
    }

    private void goNext() {
        if (nextN == null || switching || closed) return;
        if (seed == null && open)
            send(obj("t", "episode_change", "iid", nextIid, "n", nextN));
        switchEpisode(nextIid, nextN, false);
    }

    private void switchEpisode(int targetIid, int targetN, boolean together) {
        if (switching || closed || (seed == null && targetIid <= 0) || targetN < 0) return;
        savePos(true);                                           // до switching: savePos при switching виходить і не зберігає
        plErr = 0;                                               // помилки старої серії новій не приписуємо
        switching = true;
        swapping = false;
        hideHint();
        closeMenu();
        sharedNext = together;
        showSkip(0);
        closeWs();
        localRate = 1;                                           // як на сайті: нова серія — швидкість ×1
        speed(1f);
        loadIid = targetIid;                                     // iid міняємо лише в start(), коли нове відео вже встановлене
        load(targetN);
    }

    private void requestSharedNext(int wasIid, int wasN, int remaining) {
        if (closed || switching || autoNextRejected || iid != wasIid || n != wasN
                || player.getPlaybackState() != Player.STATE_ENDED)
            return;
        if (remaining == 0 || !followEpisodes || !roomShared) {
            if (nextN == null) {
                toast("Не вдалося перейти разом. Обери наступну серію вручну.");
                return;
            }
            // запасний варіант, як без «разом» (або саме щойно перемкнулись на «Сам(-а)»)
            toast(solo ? "Наступна серія за 5 секунд…" : "Не вдалося перейти разом. Наступна серія за 5 секунд…");
            h.postDelayed(() -> {
                if (!closed && !switching && iid == wasIid && n == wasN && nextN != null
                        && player.getPlaybackState() == Player.STATE_ENDED)
                    switchEpisode(nextIid, nextN, false);
            }, 5000);
            return;
        }
        if (open) send(obj("t", "auto_next"));
        h.postDelayed(() -> requestSharedNext(wasIid, wasN, remaining - 1), 1000);
    }

    private void showSkip(int mode) {
        if (mode == skipMode) return;
        skipMode = mode;
        if (mode == 0) {
            if (skip.hasFocus()) view.requestFocus();
            applySkip();
            return;
        }
        skip.setText(mode == 1 ? "Пропустити заставку" : "Наступна серія");
        applySkip();
        if (!view.isControllerFullyVisible()) focusSkip();
        else if (controllerStuck()) {                            // панель лишилась сама по собі — сховати, щоб OK тиснув кнопку
            view.hideController();
            focusSkip();
        }
    }

    /** Фокус на кнопку поверх відео — лише коли вона є і нічого іншого на екрані нема. Єдине місце з цією перевіркою. */
    private void focusSkip() {
        if (skipMode == 0 || menuKind != 0 || card.shown() || problem || closed || inPip() || isFinishing()) return;
        skip.requestFocus();
    }

    // Коли востаннє тиснули пульт / торкались екрана і коли з'явилась панель — для автоховання панелі
    private long lastKeyAt, shownAt;

    /**
     * Панель застрягла на екрані під час перегляду. Поки відкрите наше меню чи діалог швидкості — не чіпаємо.
     * Після показу панелі нічого не тиснули — ховаємо через 5 с (над заставкою — 2 с); тиснули — ховає сама
     * Media3 (4 с), а над заставкою підстраховуємо через 5 с тиші.
     */
    private boolean controllerStuck() {
        if (menuKind != 0 || !view.isControllerFullyVisible() || !hasWindowFocus() || !player.getPlayWhenReady()
                || player.getPlaybackState() != Player.STATE_READY) return false;
        long now = SystemClock.elapsedRealtime();
        if (lastKeyAt < shownAt) return now - shownAt > (skipMode == 1 ? 2000 : 5000);
        return skipMode == 1 && now - lastKeyAt >= 5000;
    }

    /** Що показати зараз: заставка — поки вона йде, «наступна» — з титрів (або останні 60 с). */
    private void updateSkip() {
        if (switching || player.getPlaybackState() == Player.STATE_IDLE) { showSkip(0); return; }
        double t = pos();
        long d = player.getDuration();
        double dur = d != C.TIME_UNSET && d > 0 ? d / 1000.0 : dur0;
        if (intro != null && !introDismissed && t >= intro[0] - 1 && t < intro[1] - 1) { showSkip(1); return; }   // як на сайті: за 1 с до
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

    private int loadIid;                   // iid наступної серії, поки її ще вантажимо (0 — немає)

    private String apiPath(Integer which) {
        return seed != null
                ? "/kino/api/seedplay/" + seed + (which != null ? "?i=" + which : "")
                : "/kino/api/play/" + (loadIid != 0 ? loadIid : iid) + (which != null ? "?n=" + which : "");
    }

    private int loadSeq;                   // номер останнього запиту load(): відповідь старішого запиту ігноруємо

    private void load(Integer which) {
        // Відповідь на старіший запит (оновлення посилання, повтор після помилки) могла прийти вже після
        // переходу на іншу серію: тоді start() ставив стару серію під новим iid, а savePos писав її позицію в нову.
        final int seq = ++loadSeq;
        Net.getJson(apiPath(which), jj -> Net.lanize(this, jj, () -> { if (seq == loadSeq) start(jj); }), err -> {
            if (closed || seq != loadSeq) return;
            if ("login".equals(err)) { expired(); return; }
            if (swapping) {                                      // легша версія не відкрилась — дивимось далі цю
                swapping = false;
                loadIid = 0;
                toast("Не вдалося перемкнути. Лишаю як було.");
                if (player.getPlaybackState() == Player.STATE_IDLE) player.prepare();
                return;
            }
            if (reloading) { backoff(err); return; }             // оновлювали посилання, а мережа впала — пробуємо ще
            android.util.Log.w("KinoTV", "load failed: " + err);   // технічна причина — лише в журнал
            if (sharedNext) {                                    // перехід почав інший глядач — не викидаємо з плеєра
                sharedNext = false; switching = false; loadIid = 0;
                Toast.makeText(getApplicationContext(), "Не вдалося перейти разом. Обери серію вручну.", Toast.LENGTH_LONG).show();
                return;
            }
            Toast.makeText(getApplicationContext(),
                    "Не вдалося відкрити серію. Перевір інтернет і Tailscale та спробуй ще раз.", Toast.LENGTH_LONG).show();
            finish();
        });
    }

    private void start(JSONObject j) {
        if (closed) return;
        try {
            boolean swapPaused = false;
            if (swapping) {                                      // інша версія того ж фільму: місце й пауза — свої
                swapping = false;
                flushSeek();
                keepAt = pos();
                swapPaused = !player.getPlayWhenReady();
            }
            filmMbit = seed == null ? j.optDouble("mbit", 0) : 0;
            stalls.clear();
            hideHint();
            n = j.getInt("n");
            if (loadIid != 0) { iid = loadIid; loadIid = 0; }
            me = j.optString("me", "");
            nextN = j.isNull("next") ? null : j.getInt("next");
            nextIid = j.isNull("next_iid") ? iid : j.getInt("next_iid");
            resume = j.optDouble("resume", 0);
            if (sharedNext) { resume = 0; sharedNext = false; }
            dur0 = j.optDouble("dur", 0);
            JSONArray ia = j.optJSONArray("intro");
            intro = ia != null && ia.length() == 2 && ia.getDouble(1) > ia.getDouble(0)
                    ? new double[]{ia.getDouble(0), ia.getDouble(1)} : null;
            outro = j.isNull("outro") ? 0 : j.optDouble("outro", 0);
            introDismissed = nextDismissed = false;              // switching знімаємо нижче, коли нове відео вже в плеєрі
            showSkip(0);
            errTries = 0;
            reloading = false;
            videoChecked = false;
            h.removeCallbacks(retryPrep);
            if (problem) hideProblem();
            String title = j.getString("title");
            String ep = j.optString("episode", "");
            isSeries = nextN != null || !ep.isEmpty();
            closeMenu();
            titleView.setText(ep.isEmpty() ? title : title + " · " + ep);

            List<MediaItem.SubtitleConfiguration> subs = new ArrayList<>();
            JSONArray sa = j.optJSONArray("subs");
            for (int i = 0; sa != null && i < sa.length(); i++) {
                JSONObject s = sa.getJSONObject(i);
                subs.add(new MediaItem.SubtitleConfiguration.Builder(Uri.parse(Net.viaLan(j, s.getString("url"))))
                        .setMimeType(MimeTypes.TEXT_VTT)
                        .setLanguage(s.optString("lang", null))
                        .setLabel(s.optString("label", null))
                        .build());
            }
            src = j.getString("src");
            lan = j.optString("lan_ok", "");
            MediaItem item = new MediaItem.Builder()
                    .setUri(Net.viaLan(j, src))        // удома — напряму по локальній мережі (src лишається для VLC)
                    // роздача — сам файл (MKV/MP4), тип програвач визначить сам; кінозал — HLS
                    .setMimeType(j.optBoolean("raw") ? null : MimeTypes.APPLICATION_M3U8)
                    .setSubtitleConfigurations(subs)
                    .setMediaMetadata(new MediaMetadata.Builder().setTitle(title).setSubtitle(ep).build())
                    .build();
            ignore(1500);
            player.setMediaItem(item, (long) ((keepAt != null ? keepAt : resume) * 1000));
            switching = false;
            keepAt = null;
            setPlaying(false);
            player.prepare();
            // «Сам(-а)» пам'ятається, а кнопка ховається з панеллю — тож кажемо про це одразу, першим словом
            toast((solo ? "👤 Сам(-а) · " : "") + (ep.isEmpty() ? title : title + " · " + ep));

            keepPlay = swapPaused || restored;                   // нове відео: сам(-а) в кімнаті — стартує саме
            restored = false;
            joinRoom();
            askLan(j);                                           // відео вже вантажиться звичайним шляхом — не чекаємо
        } catch (Exception e) {
            android.util.Log.w("KinoTV", "bad play json", e);
            Toast.makeText(getApplicationContext(),
                    "Сервер відповів несподівано. Спробуй ще раз пізніше.", Toast.LENGTH_LONG).show();
            finish();
        }
    }

    // ── Дозвіл на домашню мережу (Android 17) ───────────────────────────────
    // Без нього програма не бачить сервер удома, і відео йде через інтернет. Питаємо один раз.

    private android.app.AlertDialog lanDialog;
    private boolean lanAsking;             // відкрите системне вікно дозволу: це не «вийшов із програми»

    private void askLan(JSONObject j) {
        if (!started || closed || inPip() || !Net.lanWorthAsking(this, j)) return;
        android.content.SharedPreferences asked = getApplicationContext().getSharedPreferences("lan", MODE_PRIVATE);
        if (asked.getBoolean("asked", false)) return;
        asked.edit().putBoolean("asked", true).apply();
        // спершу одним реченням навіщо: саме системне вікно говорить лише про «пристрої поблизу»
        lanDialog = new android.app.AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setMessage("Щоб удома відео йшло напряму з сервера, а не через інтернет, дай програмі доступ до пристроїв у твоїй мережі.")
                .setPositiveButton("Далі", (d, which) -> {
                    lanAsking = true;
                    requestPermissions(new String[]{android.Manifest.permission.ACCESS_LOCAL_NETWORK}, 1);
                })
                .setNegativeButton("Не треба", null)
                .create();
        lanDialog.setOnDismissListener(d -> {
            lanDialog = null;
            lastKeyAt = SystemClock.elapsedRealtime();
            if (!closed) hideBars();
        });
        lanDialog.show();
        lanDialog.getButton(android.content.DialogInterface.BUTTON_POSITIVE).requestFocus();
    }

    @Override
    public void onRequestPermissionsResult(int code, String[] permissions, int[] results) {
        super.onRequestPermissionsResult(code, permissions, results);
        lanAsking = false;
        if (results.length > 0 && results[0] == android.content.pm.PackageManager.PERMISSION_GRANTED) Net.lanReset();
    }

    // ── Події програвача: свої дії → у кімнату ───────────────────────────────

    private final Player.Listener listener = new Player.Listener() {
        @Override
        public void onPlayWhenReadyChanged(boolean playWhenReady, int reason) {
            boolean own = playWhenReady ? ownPlays > 0 : ownPauses > 0;
            if (own) { if (playWhenReady) ownPlays--; else ownPauses--; }
            if (!playWhenReady) savePos(true);
            if (!started && !closed) {                           // не на екрані: грає — живемо, стоїть 15 хв — виходимо
                h.removeCallbacks(bgQuit);
                if (!playWhenReady) h.postDelayed(bgQuit, BG_QUIT_MS);
            }
            if (own || reason != Player.PLAY_WHEN_READY_CHANGE_REASON_USER_REQUEST) return;
            if (bg && playWhenReady) {                           // ▶ з екрана блокування — дивимось (слухаємо) далі
                leaveBg();
                if (st != null && !roomShared) { local("play"); return; }   // сам: звідси, а не з «віртуальної» позиції кімнати
            }
            if (st != null && playWhenReady != st.playing) local(playWhenReady ? "play" : "pause");
        }

        @Override
        public void onEvents(Player p, Player.Events events) {
            if (!closed && events.containsAny(Player.EVENT_PLAY_WHEN_READY_CHANGED, Player.EVENT_PLAYBACK_STATE_CHANGED,
                    Player.EVENT_PLAYBACK_SUPPRESSION_REASON_CHANGED)) updatePlayButton();
        }

        @Override
        public void onPlaybackParametersChanged(androidx.media3.common.PlaybackParameters pp) {
            // швидкість змінила людина (віконце/блокування), а не наша підгонка
            if (closed || Math.abs(pp.speed - speedSet) < 1e-3 || ignoring() || switching || problem) return;
            long nowMs = SystemClock.elapsedRealtime();
            if (nowMs - lastChosen < 1000) { h.post(() -> { if (!closed) speed(base()); }); return; }   // не частіше разу на секунду
            lastChosen = nowMs;
            chosen(pp.speed);
        }

        @Override
        public void onPositionDiscontinuity(Player.PositionInfo o, Player.PositionInfo nw, int reason) {
            if (reason != Player.DISCONTINUITY_REASON_SEEK) return;
            seekedAt = SystemClock.elapsedRealtime();
            if (ownSeeks > 0) { ownSeeks--; return; }
            // Крок назад на 5 с: пристрій, що трохи випередив кімнату, після нього все ще «поруч» з нею —
            // тому шлемо перемотку й за довжиною самого стрибка
            if (st != null && (Math.abs(pos() - expected()) > 1.5 || Math.abs(nw.positionMs - o.positionMs) > 1500)) local("seek");
        }

        @Override
        public void onMediaItemTransition(MediaItem item, int reason) {
            prevState = Player.STATE_IDLE;                       // нове відео: перше вантаження — не зависання
        }

        @Override
        public void onPlaybackStateChanged(int state) {
            if (state == Player.STATE_BUFFERING && prevState == Player.STATE_READY && player.getPlayWhenReady() && !bg
                    && SystemClock.elapsedRealtime() - seekedAt > SEEK_GRACE_MS)
                stalls.add(SystemClock.elapsedRealtime());
            prevState = state;
            if (state == Player.STATE_BUFFERING && !jumpedRecently() && !ignoring() && player.getPlayWhenReady()) {
                bufFrom = SystemClock.elapsedRealtime();
                bufBytes = guard.total();
            }
            if (state == Player.STATE_READY) {
                if (bufFrom > 0) {
                    double w = (SystemClock.elapsedRealtime() - bufFrom) / 1000.0;
                    if (w > 0.3) {                                   // у журнал — підсумком, раз на хвилину
                        stallN++;
                        stallSec += w;
                        stallBytes += guard.total() - bufBytes;
                    }
                }
                bufFrom = 0;
                errTries = 0;
                reauth = false;
                apply("load");
            }
            if (state == Player.STATE_ENDED) {
                savePos(true);
                if (nextN != null && !switching) {
                    if (seed == null && roomShared && followEpisodes) {
                        autoNextRejected = false;
                        toast("Чекаю, чи перейдуть разом…");
                        requestSharedNext(iid, n, 5);
                        return;
                    }
                    toast("Наступна серія за 5 секунд…");
                    int was = n, wasIid = iid;
                    h.postDelayed(() -> {
                        // відмотали назад під час відліку — серія вже не скінчилась, не перемикаємо
                        if (n == was && iid == wasIid && nextN != null && player.getPlaybackState() == Player.STATE_ENDED)
                            switchEpisode(nextIid, nextN, false);
                    }, 5000);
                }
            }
        }

        @Override
        public void onPlayerError(PlaybackException e) {
            if (!closed) failed(e);
        }

        @Override
        public void onTracksChanged(Tracks tracks) {
            if (!closed) checkVideo(tracks);
            if (!closed) view.post(PlayerActivity.this::liftSubtitles);   // нове відео — інші розміри кадру
        }
    };

    private double pos() {
        return player.getCurrentPosition() / 1000.0;
    }

    // ── Швидкість інтернету ─────────────────────────────────────────────────
    // Рядок «Інтернет» у ⚙ і підказка, коли фільм кілька разів зупинявся, а швидкості менше, ніж треба.
    // Роздачі — без цього: там один довгий запит, заміри зʼявляються лише після перемотки чи паузи.
    private static final long STALL_WINDOW_MS = 180_000, SEEK_GRACE_MS = 10_000, HINT_OK_GUARD_MS = 800;
    private static final int ORANGE = 0xFFFFB454;
    private static final Set<Integer> hintKept = new HashSet<>();   // «Лишити»: про ці фільми вже не нагадуємо
    private final NetSpeed netSpeed = new NetSpeed();
    private final java.util.ArrayDeque<Long> stalls = new java.util.ArrayDeque<>();
    private SpeedCard card;
    private double filmMbit;               // середній бітрейт відео з сервера, Мбіт/с; 0 — невідомо
    private long seekedAt, hintShownAt;
    private int prevState = Player.STATE_IDLE;
    private boolean hintLoading, swapping;
    private String shownSpeed = "";

    private final androidx.media3.exoplayer.upstream.BandwidthMeter.EventListener meter = (elapsedMs, got, estimate) -> {
        netSpeed.sample(elapsedMs, got);
        if (menuKind == 1 && !speedText().equals(shownSpeed)) refreshSettings();
    };

    /** Скільки треба на цій швидкості перегляду; 0 — невідомо. */
    private double needMbit() {
        return filmMbit * Math.max(1, base());
    }

    // Наявну швидкість округлюємо вниз, потрібну вгору: «зараз 5, а треба 5» не вийде
    private static int down(double v) {
        return (int) Math.floor(v);
    }

    private static int up(double v) {
        return (int) Math.ceil(v);
    }

    private String speedText() {
        double have = netSpeed.mbit();
        return have <= 0 ? "ще міряю" : have < 1 ? "менше 1 Мбіт/с" : down(have) + " Мбіт/с";
    }

    private PlayerMenu.Row speedRow() {
        double have = netSpeed.mbit(), need = needMbit();
        boolean low = have > 0 && need > 0 && have < need * 1.3;
        String hint = need > 0 ? "Фільму треба близько " + up(need) + (low ? " — запасу мало" : "") : null;
        shownSpeed = speedText();
        PlayerMenu.Row r = new PlayerMenu.Row("Інтернет", hint, shownSpeed, false, () -> { });
        if (low) r.valueColor = ORANGE;
        else if (have <= 0) r.valueColor = 0xFFD3D7DE;
        return r;
    }

    /** Чи можна зараз показати підказку і чи є про що. */
    private boolean hintWanted() {
        long now = SystemClock.elapsedRealtime();
        while (!stalls.isEmpty() && now - stalls.peek() > STALL_WINDOW_MS) stalls.poll();
        double have = netSpeed.mbit(), need = needMbit();
        return stalls.size() >= 2 && seed == null && have > 0 && need > 0 && have < need && !hintKept.contains(iid)
                && !closed && !problem && !bg && !switching && !swapping && menuKind == 0 && speedDialog == null
                && skipMode == 0 && !inPip() && player.getPlayWhenReady();
    }

    private void checkHint() {
        if (card.shown() || hintLoading || !hintWanted()) return;
        hintLoading = true;
        final int wasIid = iid, wasN = n;
        Net.getJson("/kino/api/versions/" + wasIid + "/" + wasN, j -> {
            hintLoading = false;
            if (iid == wasIid && n == wasN && !card.shown() && hintWanted()) showHint(j);
        }, err -> {
            hintLoading = false;
            if (iid == wasIid && n == wasN && !card.shown() && hintWanted()) showHint(null);
        });
    }

    /** Легша версія цього ж фільму (як lighter_version на сервері): спершу 1080p, з кількох найменша. */
    private static JSONObject lighter(JSONObject j, int current) {
        JSONArray a = j == null ? null : j.optJSONArray("versions");
        if (a == null) return null;
        long mine = 0;
        for (int i = 0; i < a.length(); i++) {
            JSONObject v = a.optJSONObject(i);
            if (v != null && v.optInt("iid") == current) mine = v.optLong("bytes");
        }
        JSONObject best = null;
        for (int i = 0; i < a.length(); i++) {
            JSONObject v = a.optJSONObject(i);
            if (v == null || v.optInt("iid") <= 0 || v.optInt("iid") == current) continue;
            String q = v.optString("quality");
            long size = v.optLong("bytes");
            if (!q.endsWith("p") || size <= 0 || size >= mine) continue;   // лише відома, не 4K і справді менша
            boolean full = "1080p".equals(q), bestFull = best != null && "1080p".equals(best.optString("quality"));
            if (best == null || full && !bestFull || full == bestFull && size < best.optLong("bytes")) best = v;
        }
        return best;
    }

    private void showHint(JSONObject versions) {
        Format f = player.getVideoFormat();
        boolean uhd = f != null && (f.width > 3000 || f.height > 1600);
        JSONObject v = lighter(versions, iid);
        String swap = null;
        if (v != null) {
            String q = v.optString("quality");
            boolean same = !uhd && f != null && q.equals("1080p") && f.width > 1700;
            swap = same ? "Перемкнути на легшу версію" : "Перемкнути на " + q;
        }
        final int target = v == null ? 0 : v.optInt("iid");
        double have = netSpeed.mbit();
        card.show("Інтернет не встигає за " + (uhd ? "4K" : "цією якістю"),
                "Зараз " + (have < 1 ? "менше 1" : String.valueOf(down(have))) + " Мбіт/с, а треба близько " + up(needMbit()) + ".",
                swap, () -> switchVersion(target), this::keepVersion);
        hintShownAt = SystemClock.elapsedRealtime();
        h.removeCallbacks(hintTimeout);
        h.postDelayed(hintTimeout, HINT_SHOW_MS);
        applySkip();
        if (view.isControllerFullyVisible()) view.hideController();   // фокус на картку поставить слухач панелі
        card.focus();
    }

    private static final long HINT_SHOW_MS = 25_000;
    /** Без відповіді картка не висить до кінця серії (ховала б «Пропустити» й забирала стрілки пульта). */
    private final Runnable hintTimeout = () -> {
        stalls.clear();                                          // знову — лише після нових зависань
        hideHint();
        focusSkip();
    };

    private void hideHint() {
        h.removeCallbacks(hintTimeout);
        if (!card.shown()) return;
        boolean had = card.hasFocus();
        card.hide();
        if (had) view.requestFocus();
        applySkip();
    }

    private void keepVersion() {
        hintKept.add(iid);
        hideHint();
        focusSkip();
    }

    /** Та сама кімната й прогрес (у версій вони спільні); відео перемкнеться, коли прийдуть нові посилання. */
    private void switchVersion(int target) {
        if (closed || switching || swapping || target <= 0) return;
        hideHint();
        stalls.clear();                                          // не вдасться перемкнути — не показувати картку одразу знову
        savePos(true);
        swapping = true;
        loadIid = target;
        toast("Перемикаю…");
        load(n);
    }

    // ── Швидкість перегляду (0,5–2×) ────────────────────────────────────────
    // Спільна швидкість кімнати — в st.rate; без кімнати (чи поки вона не відповіла) — своя, localRate.
    // speedSet — що виставили ми самі (підгонка, база): будь-яка інша зміна плеєра — вибір людини.
    private static final float[] RATES = {0.5f, 0.75f, 1f, 1.25f, 1.5f, 1.75f, 2f};
    private float speedSet = 1f, localRate = 1f;
    private double prevRate = 1;
    private long lastChosen;
    private android.app.AlertDialog speedDialog;

    private float base() {
        return st != null ? (float) st.rate : localRate;
    }

    /** Програмно виставити швидкість (не вибір людини, у кімнату не шлеться). */
    private void speed(float x) {
        speedSet = x;
        if (Math.abs(player.getPlaybackParameters().speed - x) > 1e-3) player.setPlaybackSpeed(x);
        updateSpeedRow();
    }

    private static String rateText(double r) {
        String t = String.format(java.util.Locale.US, "%.2f", r).replaceAll("0+$", "").replaceAll("\\.$", "");
        return "×" + t.replace('.', ',');
    }

    private float shownRate = 1f;

    /** speed() кличе tick щосекунди — меню перемальовуємо лише коли база справді інша. */
    private void updateSpeedRow() {
        if (shownRate == base()) return;
        shownRate = base();
        refreshSettings();
    }

    /** Людина обрала швидкість: у кімнаті — для всіх, інакше лише в себе. */
    private void chosen(double r) {
        if (seed != null) {                                      // роздачі: швидкість не підтримується — повертаємо ×1
            localRate = 1;
            h.post(() -> { if (!closed) speed(1f); });
            return;
        }
        r = Math.min(2, Math.max(0.5, Math.round(r * 20) / 20.0));
        if (st != null && ws != null && open) {
            prevRate = st.rate;
            st = new Room(st.playing, expected(), 0, r);          // свою зміну показуємо одразу
            send(obj("t", "rate", "rate", r));
        } else {
            localRate = (float) r;
        }
        final float fr = base();
        h.post(() -> { if (!closed) speed(fr); });               // не всередині виклику плеєра
        updateSpeedRow();
    }

    private void showSpeedMenu() {
        if (closed || problem || seed != null) return;
        String[] labels = new String[RATES.length];
        int cur = 2;
        double b = base(), bd = 9;
        for (int i = 0; i < RATES.length; i++) {
            labels[i] = rateText(RATES[i]) + (RATES[i] == 1f ? " (звичайна)" : "");
            if (Math.abs(RATES[i] - b) < bd) { bd = Math.abs(RATES[i] - b); cur = i; }
        }
        if (speedDialog != null) speedDialog.dismiss();
        speedDialog = new android.app.AlertDialog.Builder(this, android.R.style.Theme_DeviceDefault_Dialog_Alert)
                .setTitle(st != null && !solo ? "Швидкість для всіх у кімнаті" : "Швидкість")
                .setSingleChoiceItems(labels, cur, (dlg, which) -> {
                    dlg.dismiss();
                    if (Math.abs(RATES[which] - base()) > 1e-6) chosen(RATES[which]);
                })
                .create();
        speedDialog.setOnDismissListener(d -> {
            speedDialog = null;
            lastKeyAt = SystemClock.elapsedRealtime();           // кнопки діалогу сюди не доходять: людина щойно тут
            if (!closed) view.setControllerShowTimeoutMs(PANEL_TIMEOUT_MS);
            hideBars();
        });
        view.setControllerShowTimeoutMs(0);                      // панель чекає під діалогом: «Назад» повертає на неї
        speedDialog.show();
    }

    private double expected() {
        if (st == null) return 0;
        if (!st.playing) return st.pos;
        // після перемоту/старту сервер «тримає» годинник на pos ще hold с (поки всі довантажуються)
        return st.pos + Math.max(0, (SystemClock.elapsedRealtime() - st.recv) / 1000.0 - st.hold) * st.rate;
    }

    // «Тихе вікно» після власних змін плеєра: лише щоб не рахувати довантаження зависанням і не вважати вибором людини
    // зміну швидкості, яку повернув сам плеєр. Пауза й перемотка від нього НЕ залежать (див. ownPlays/ownSeeks).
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
        seek((long) (Math.max(0, t) * 1000));
    }

    private boolean jumpedRecently() {
        return SystemClock.elapsedRealtime() - lastJump < 4000;
    }

    private void local(String type) {
        if (st == null) return;
        boolean playing = "play".equals(type) || (!"pause".equals(type) && st.playing);
        st = new Room(playing, pos(), 0, st.rate);           // одразу, щоб tick не «відкотив» свою дію
        if ("seek".equals(type)) {                           // перемотку — трохи згодом: раптом ще клацають
            seekWaiting = true;
            h.removeCallbacks(sendSeek);
            h.postDelayed(sendSeek, SEEK_SEND_MS);
            return;
        }
        flushSeek();                                         // спершу перемотка, тоді пауза чи старт
        act(type, pos());
    }

    private void flushSeek() {
        if (!seekWaiting) return;
        h.removeCallbacks(sendSeek);
        seekWaiting = false;
        if (st != null) act("seek", pos());
    }

    /** play/pause/seek у кімнату; поки нема відлуння, старіші стани не застосовуємо. */
    private void act(String type, double at) {
        if (send(obj("t", type, "pos", at))) echo.sent(SystemClock.elapsedRealtime());
    }

    // Розійшлись на кілька секунд — НЕ стрибаємо (стрибок = нове місце вантажиться = картинка на секунду застигає,
    // а після кожного довантаження стрибали знову — фризи йшли ланцюжком), а плавно доганяємо швидкістю 0,9–1,1×.
    // Стрибок — лише коли розійшлись далеко або людина сама перемотала / поставила паузу.
    private static final double FAR = 4.0;

    private void apply(String why) {
        apply(why, false);
    }

    /**
     * Підігнати програвач під стан кімнати. why — що сталось: play/pause/seek (дія людини), join/leave, load.
     * Стрибаємо лише на дію людини; решту (load, join, leave…) доганяє tick — плавно або стрибком із запасом.
     * Свій же перемот, що повернувся від сервера, — не стрибаємо вдруге, лише ▶/⏸.
     */
    private void apply(String why, boolean own) {
        if (st == null || player.getPlaybackState() == Player.STATE_IDLE || problem || bg) return;
        ignore(600);
        double exp = expected();
        boolean act = "play".equals(why) || "pause".equals(why) || "seek".equals(why) || "resume".equals(why);
        boolean mine = "seek".equals(why) && own;
        if (act && !mine && Math.abs(pos() - exp) > 1.0) {
            diag("jump", pos() - exp, why);
            jump(exp + (st.playing ? 1 : 0), false);   // +1 с на довантаження
        }
        setPlaying(st.playing);
        speed(base());                                           // база кімнати; підгонку додає tick
    }

    /** Раз на секунду: плавна підгонка (0,95×/1,05×) або стрибок, і збереження позиції. */
    private final Runnable tick = new Runnable() {
        @Override
        public void run() {
            if (closed) return;
            h.postDelayed(this, 1000);
            if (player.isPlaying()) savePos(false);
            sendStat();
            flushStalls();
            if (problem) return;                                 // на екрані повідомлення — кімнату не доганяємо
            checkSlow();
            updateSkip();
            checkHint();
            // Панель керування інколи лишалась на екрані під час перегляду (і закривала «Пропустити заставку») — ховаємо самі
            if (controllerStuck()) view.hideController();
            if (st == null || ws == null || player.getPlaybackState() != Player.STATE_READY) return;
            double d = pos() - expected();
            if (st.playing) {
                if (!player.getPlayWhenReady()) { ignore(600); setPlaying(true); return; }
                if (Math.abs(d) > FAR) {
                    if (jumpedRecently()) return;               // попередній стрибок ще вантажиться
                    speed(base());
                    diag("jump", d, "tick");
                    jump(expected(), d < 0);
                    // наздоганяння — не перемотка людини: не рахуємо лише довантаження від самого стрибка,
                    // інакше на повільному інтернеті ці стрибки сховали б усі зупинки
                    seekedAt = SystemClock.elapsedRealtime() - SEEK_GRACE_MS + 1500;
                }
                else if (Math.abs(d) > 1.0) speed(base() * (d > 0 ? 0.9f : 1.1f));
                else if (Math.abs(d) > 0.3) speed(base() * (d > 0 ? 0.95f : 1.05f));
                else speed(base());
            } else {
                if (player.getPlayWhenReady()) { ignore(600); setPlaying(false); }
                if (Math.abs(d) > 0.5 && !jumpedRecently()) jump(expected(), false);
            }
        }
    };

    private void savePos(boolean force) {
        if (switching) return;                             // перехід на іншу серію: плеєр ще зі старою позицією
        long d = player.getDuration();
        double dur = d != C.TIME_UNSET && d > 0 ? d / 1000.0 : dur0;
        double p = pos();
        if (seed != null || dur <= 0 || p < 5) return;     // роздачі не в історії
        long now = SystemClock.elapsedRealtime();
        if (!force && now - lastSave < 15_000) return;
        lastSave = now;
        JSONObject body = obj("iid", iid, "n", n, "pos", Math.min(p, dur), "dur", dur);
        try { body.put("pl", playerStat((int) Math.round(netSpeed.mbit() * 1000))); } catch (Exception ignored) { }
        Net.postJson("/kino/api/pos", body);
    }

    // ── Замір для сторінки «Хто дивиться» ──────────────────────────────────
    // Ті самі поля, що шле сайт (kino.js, playerStat): kbit, buf (с наперед), h, err (помилок з минулого разу).
    // Чого не знаємо — того не шлемо.
    private static final long STAT_EVERY_MS = 15_000;
    private long lastStat;
    private int plErr;

    private JSONObject playerStat(int kbit) {
        JSONObject o = obj("buf", Math.max(0, Math.round(player.getTotalBufferedDuration() / 1000.0)));
        try {
            if (kbit > 0) o.put("kbit", kbit);
            int height = player.getVideoSize().height;
            if (height > 0) o.put("h", height);
            if (plErr > 0) { o.put("err", plErr); plErr = 0; }
        } catch (Exception ignored) { }
        return o;
    }

    /** Роздача позицію не зберігає — замір іде повідомленням у кімнату, як на сайті. Без швидкості: там один
     *  довгий запит, і її заміри застарівають. Свого таймера нема — з tick. */
    private void sendStat() {
        int state = player.getPlaybackState();
        if (seed == null || !open || switching || !player.getPlayWhenReady()
                || state != Player.STATE_READY && state != Player.STATE_BUFFERING) return;
        long now = SystemClock.elapsedRealtime();
        if (now - lastStat < STAT_EVERY_MS) return;
        lastStat = now;
        send(obj("t", "stat", "pl", playerStat(0)));
    }

    // ── WebSocket кімнати ───────────────────────────────────────────────────

    /** Зайти в кімнату з чистого аркуша: стан і незіслані дії попереднього з'єднання — в минулому. */
    private void joinRoom() {
        st = null;
        firstState = true;
        roomShared = false;
        who.clear();
        names.clear();
        closeWs();                                               // двічі start() (повтор load) — без зайвого з'єднання
        connect();
    }

    private void connect() {
        if (closed) return;
        int gen = ++wsGen;
        String url = Net.BASE.replaceFirst("^http", "ws")
                + (seed != null ? "/kino/ws/s/" + seed + "/" + n : "/kino/ws/" + iid + "/" + n)
                + (solo ? "?solo=1" : "");
        ws = Net.HTTP.newWebSocket(Net.req("").url(url).build(), new WebSocketListener() {
            @Override
            public void onOpen(WebSocket s, Response r) {
                h.post(() -> {
                    if (gen != wsGen) return;
                    retry = 0;
                    open = true;
                    // playing — як на сайті: порожня кімната (своя чи після обриву) не стає на паузу
                    send(obj("t", "hello", "pos", pos() > 1 ? pos() : resume, "playing", player.getPlayWhenReady(),
                            "auto_next_v1", true, "rate_v1", true, "follow_episodes", followEpisodes));
                    h.removeCallbacks(pinger);
                    if (bg) return;                              // у фоні не пінгуємо — повернемось, тоді й почнемо
                    ping();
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
            if (closed || bg) return;
            ping();
            h.postDelayed(this, 10_000);
        }
    };

    private void dropped(int gen, int code) {
        if (gen != wsGen || closed) return;
        h.removeCallbacks(pinger);
        ws = null;
        open = false;
        if (st != null && seed == null) localRate = (float) st.rate;   // обрив: швидкість не стрибає на ×1
        st = null;
        myCid = 0;
        forgetActs();
        speed(base());                                           // кімнати нема — лишається власна швидкість
        if (code == 4403) {
            // сервер так само (403, не 401) відповідає, коли вхід закінчився: перевіряємо, чи сесія ще жива
            Net.getJson(apiPath(n), j -> {
                if (gen == wsGen && !closed) alone();
            }, err -> {
                if (closed) return;
                if ("login".equals(err)) expired();
                else if (gen == wsGen) alone();
            });
            return;
        }
        retry = Math.min(retry + 1, 6);
        h.postDelayed(() -> { if (gen == wsGen && !closed) connect(); }, 1000L * retry);
    }

    private void alone() {
        toast("Дивитись разом не вдалося — дивишся сам(-а). Перевір Tailscale.");
        if (!problem && !bg) setPlaying(true);
    }

    private void closeWs() {
        keepAt = null;                                           // оновлення посилання, якщо було, вже не актуальне
        reloading = false;
        roomShared = false;
        wsGen++;
        if (ws != null) ws.close(1000, "bye");
        ws = null;
        open = false;
        st = null;
        myCid = 0;
        h.removeCallbacks(pinger);                               // інакше старий таймер слав би ping раніше за «hello»
        forgetActs();
    }

    /** З'єднання з кімнатою нема: відлуння вже не прийдуть, незіслана перемотка не потрібна. */
    private void forgetActs() {
        h.removeCallbacks(sendSeek);
        seekWaiting = false;
        echo.reset();
    }

    private static JSONObject obj(Object... kv) {
        JSONObject o = new JSONObject();
        try {
            for (int i = 0; i + 1 < kv.length; i += 2) o.put((String) kv[i], kv[i + 1]);
        } catch (org.json.JSONException ignored) {
        }
        return o;
    }

    private boolean send(JSONObject o) {
        return ws != null && ws.send(o.toString());
    }

    private void onMsg(String text) {
        JSONObject d;
        try {
            d = new JSONObject(text);
        } catch (Exception e) {
            return;
        }
        String t = d.optString("t");
        if ("episode_change".equals(t)) {
            if (seed == null && followEpisodes)
                switchEpisode(d.optInt("iid", 0), d.optInt("n", -1), true);
            return;
        }
        if ("auto_next_unsupported".equals(t)) {
            if (!autoNextRejected)
                toast("Не всі пристрої підтримують спільний перехід. Обери серію вручну.");
            autoNextRejected = true;
            return;
        }
        if ("auto_next".equals(t)) {
            int targetIid = d.optInt("iid", 0), targetN = d.optInt("n", -1);
            if (seed == null && followEpisodes && nextN != null && targetIid == nextIid
                    && targetN == nextN && !switching && !closed) {
                switchEpisode(targetIid, targetN, true);
            }
            return;
        }
        if ("rate_unsupported".equals(t)) {
            toast("У кімнаті хтось зі старою версією — швидкість не змінити. Хай оновить програму.");
            if (st != null) {                                    // повертаємо те, що було до нашого вибору
                st = new Room(st.playing, expected(), 0, prevRate);
                speed(base());
            }
            return;
        }
        if ("pong".equals(t)) {
            rttMs = SystemClock.elapsedRealtime() - d.optLong("c");
            return;
        }
        if ("welcome".equals(t)) { myCid = d.optInt("cid", 0); return; }
        if ("drop".equals(t)) { echo.dropped(); return; }    // сервер відкинув дію (забагато за 5 с) — відлуння не буде
        if ("speed".equals(t)) {                             // «Разом»: чийсь результат перевірки швидкості
            String note = d.optString("note");
            if (!note.isEmpty()) toast(note);
            return;
        }
        if (!"state".equals(t)) return;
        String why = d.optString("why"), by = d.optString("by");
        boolean own = isMine(d, by);
        // свої дії ще в дорозі (чи перемотка чекає відправки) — стан старіший за них, за ним не підганяємось.
        // echo.stale() першим: відлуння рахуємо навіть тоді, коли чекає перемотка
        boolean old = echo.stale(SystemClock.elapsedRealtime(),
                own && ("play".equals(why) || "pause".equals(why) || "seek".equals(why))) || seekWaiting;
        boolean playing = d.optBoolean("playing");
        // hold (нові сервери): годинник кімнати стоїть на pos ще hold с від відправки; до нас лист ішов ~rtt/2.
        // Без hold (старі сервери) — 0: виходить pos + rtt/2 + скільки минуло, як і раніше.
        double hold = d.optDouble("hold", 0);
        if (Double.isNaN(hold) || hold < 0) hold = 0;
        double rate = d.optDouble("rate", 1);
        if (Double.isNaN(rate) || rate < 0.25 || rate > 4 || seed != null) rate = 1;   // роздачі: швидкості кімнати нема
        if (!old) st = new Room(playing, d.optDouble("pos"), playing ? hold - rttMs / 2000.0 : 0, rate);

        JSONArray list = d.optJSONArray("who");
        Set<String> now = new HashSet<>();
        Map<String, String> nowNames = new HashMap<>();
        for (int i = 0; list != null && i < list.length(); i++) {
            JSONObject p = list.optJSONObject(i);
            if (p == null) continue;
            String id = p.optString("id");
            String nm = p.optString("name", "");
            now.add(id);
            if (!nm.isEmpty()) nowNames.put(id, nm);
            if (!firstState && !who.contains(id) && !id.equals(me))
                toast("👋 " + (nm.isEmpty() ? "Хтось" : nm) + " зайшов(-ла)");
        }
        if (!firstState && ("join".equals(why) || "leave".equals(why))) {
            for (String id : who) {
                if (now.contains(id)) continue;
                String nm = names.get(id);
                toast("🚪 " + (nm == null || nm.isEmpty() ? "Хтось" : nm) + " вийшов(-ла)");
                break;
            }
        } else if (!by.isEmpty() && !"0".equals(by) && !own) {
            String name = d.optString("byName");
            if ("pause".equals(why)) toast("⏸ " + name + " — пауза");
            else if ("play".equals(why)) toast("▶ " + name + " — далі");
            else if ("seek".equals(why)) toast("⏩ " + name + " перемотує");
            else if ("rate".equals(why)) toast("⚡ " + name + " — швидкість " + rateText(rate));
        }
        who.clear();
        who.addAll(now);
        roomShared = d.optInt("viewers", now.size()) > 1;
        names.clear();
        names.putAll(nowNames);

        if (firstState) {
            firstState = false;
            // у кімнаті сам (і з інших своїх пристроїв теж) — стартуємо; після кнопки «Разом» — лише якщо й так грало
            if (!roomShared && !playing && (!keepPlay || player.getPlayWhenReady())) {
                st = new Room(true, st.pos, 0, st.rate);
                act("play", st.pos);
            } else if (now.size() > 1) {
                toast("👥 З тобою дивляться: " + (now.size() - 1));
            }
        }
        if (!old) apply(why, own);
    }

    private int myCid;                     // id нашого з'єднання з кімнатою (з «welcome»); 0 — ще не знаємо

    /** Дія наша? За id з'єднання (той самий акаунт може бути й на ПК); старий сервер cid не шле — тоді за автором. */
    private boolean isMine(JSONObject d, String by) {
        int cid = d.optInt("cid", -1);
        if (myCid != 0 && cid != -1) return cid == myCid;
        return !me.isEmpty() && me.equals(by);
    }

    // ── Діагностика: коли чекали завантаження або стрибали — у журнал сайту ───

    private long bufFrom, lastDiag;
    private int stallN;                    // скільки разів чекали довантаження з минулого звіту
    private double stallSec;               // і скільки секунд разом
    private long bufBytes, stallBytes;     // байти шматків: на початку чекання і за всі чекання
    private long stallFrom = SystemClock.elapsedRealtime();   // з якого моменту рахуємо

    private boolean diag(String kind, double val, String why) {
        long now = SystemClock.elapsedRealtime();
        if (!open || now - lastDiag < 2000) return false;    // до «hello» сервер прийняв би це за привітання
        lastDiag = now;
        send(obj("t", "diag", "k", kind, "v", Math.round(val * 10) / 10.0,
                "w", why == null ? "" : why, "pos", Math.round(pos())));
        return true;
    }

    private int slowKbit = -1;             // кинули повільне з'єднання, а в журнал ще не написали
    private double slowBuf;

    /** Шматок ледь крапає, а запас тане — сторож кидає з'єднання; у журнал: запас і швидкість тоді. */
    private void checkSlow() {
        double ahead = player.getTotalBufferedDuration() / 1000.0;
        int kbit = guard.check(ahead, filmMbit);
        if (kbit >= 0) {
            slowKbit = kbit;
            slowBuf = ahead;
            android.util.Log.w("KinoTV", "slow segment dropped: " + kbit + " kbit/s, buffer " + Math.round(ahead) + " s");
        }
        if (slowKbit >= 0 && diag("reconnect", slowBuf, slowKbit + "k")) slowKbit = -1;
    }

    /** Частота зависань: не більше одного «stall» на хвилину — v = секунд чекали разом,
     *  w = «buf xN/Ms Kk Bs»: K — з якою швидкістю (кбіт/с) ішли шматки, поки чекали; B — запас зараз, с.
     *  Роздачі (не HLS) — без швидкості. */
    private void flushStalls() {
        long now = SystemClock.elapsedRealtime();
        if (stallN == 0) { stallFrom = now; return; }           // вікно рахуємо від першого зависання, а не від старту
        if (lastStallSent > 0 && now - lastStallSent < 60_000) return;
        long win = Math.max(1, (now - stallFrom) / 1000);
        String speed = seed != null || stallSec <= 0 ? "" : " " + Math.round(stallBytes * 8 / stallSec / 1000) + "k";
        if (!diag("stall", stallSec, "buf x" + stallN + "/" + win + "s" + speed
                + " " + player.getTotalBufferedDuration() / 1000 + "s")) return;   // не пішло — спробуємо в наступному tick
        stallBytes = 0;
        lastStallSent = now;
        stallFrom = now;
        stallN = 0;
        stallSec = 0;
    }

    private long lastStallSent;

    // ── Віконце поверх інших програм (телефон) ─────────────────────────────

    private boolean pipAllowed() {
        return android.os.Build.VERSION.SDK_INT >= 26
                && getPackageManager().hasSystemFeature(android.content.pm.PackageManager.FEATURE_PICTURE_IN_PICTURE)
                && !getPackageManager().hasSystemFeature(android.content.pm.PackageManager.FEATURE_LEANBACK);  // ТВ — ні
    }

    private void enterPip() {
        if (android.os.Build.VERSION.SDK_INT < 26 || !pipAllowed() || closed) return;
        try {
            androidx.media3.common.VideoSize vs = player.getVideoSize();
            int w = vs.width > 0 ? vs.width : 16, hh = vs.height > 0 ? vs.height : 9;
            // Android дозволяє пропорції лише від 1:2,39 до 2,39:1
            double r = Math.max(1 / 2.39, Math.min(2.39, (double) w / hh));
            android.app.PictureInPictureParams.Builder b = new android.app.PictureInPictureParams.Builder()
                    .setAspectRatio(new android.util.Rational((int) Math.round(r * 1000), 1000));
            enterPictureInPictureMode(b.build());
        } catch (Exception e) {
            toast("Не вдалося відкрити віконце. Спробуй ще раз.");
        }
    }

    @Override
    protected void onUserLeaveHint() {                           // «Додому», коли відео йде → у віконце
        super.onUserLeaveHint();
        if (!lanAsking && player != null && player.isPlaying()) enterPip();
    }

    @Override
    public void onPictureInPictureModeChanged(boolean inPip, android.content.res.Configuration c) {
        super.onPictureInPictureModeChanged(inPip, c);
        swallowUp = 0;
        if (inPip) { closeMenu(); hideHint(); }
        view.setUseController(!inPip && !problem);               // у віконці — лише відео й субтитри
        view.post(this::liftSubtitles);
        if (inPip) { view.hideController(); showSkip(0); return; }
        applySkip();
        // віконце закрили хрестиком (а не розгорнули): Android зупиняє програвач — виходимо, як раніше
        leftPipAt = SystemClock.elapsedRealtime();
        if (!started && !closed) { shutdown(); finish(); }
    }

    private boolean inPip() {
        return android.os.Build.VERSION.SDK_INT >= 24 && isInPictureInPictureMode();
    }

    // ── Пульт ───────────────────────────────────────────────────────────────

    @Override
    public boolean dispatchKeyEvent(KeyEvent e) {
        int k = e.getKeyCode();
        lastKeyAt = SystemClock.elapsedRealtime();
        if (swallowUp != 0 && k == swallowUp) {                  // утримання (повтори) й відпускання клавіші, яку вже обробили
            if (e.getAction() == KeyEvent.ACTION_UP) swallowUp = 0;
            return true;
        }
        if (k == KeyEvent.KEYCODE_MEDIA_NEXT) {                  // кнопка ⏭ на пульті
            if (e.getAction() == KeyEvent.ACTION_DOWN && nextN != null) goNext();
            return true;
        }
        if (k == KeyEvent.KEYCODE_MEDIA_PREVIOUS) {              // ⏮ — як ⏪, а не «на початок» для всієї кімнати
            if (!problem && e.getAction() == KeyEvent.ACTION_DOWN) {
                player.seekBack();
                view.showController();
            }
            return true;
        }
        if (problem) return super.dispatchKeyEvent(e);          // повідомлення: стрілки й OK — по його кнопках
        if (menuKind != 0) {                                     // меню: стрілки по рядках, OK і «Назад» — як звичайно
            if (menu.arrows(e)) return true;
            return view.dispatchMediaKeyEvent(e) || super.dispatchKeyEvent(e);   // перше — лише медіаклавіші
        }
        if (card.shown() && !view.isControllerFullyVisible()) {
            boolean down = e.getAction() == KeyEvent.ACTION_DOWN;
            if (k == KeyEvent.KEYCODE_DPAD_CENTER || k == KeyEvent.KEYCODE_ENTER || k == KeyEvent.KEYCODE_NUMPAD_ENTER) {
                // щойно зʼявилась — OK, яким хотіли поставити паузу, нічого не натискає
                if (down && SystemClock.elapsedRealtime() - hintShownAt < HINT_OK_GUARD_MS) { swallowUp = k; return true; }
                if (!card.hasFocus()) { card.focus(); swallowUp = down ? k : 0; return true; }
                return super.dispatchKeyEvent(e);
            }
            if (k == KeyEvent.KEYCODE_DPAD_LEFT || k == KeyEvent.KEYCODE_DPAD_RIGHT) {
                if (down) card.move(k == KeyEvent.KEYCODE_DPAD_LEFT);
                return true;
            }
            if (k == KeyEvent.KEYCODE_DPAD_UP || k == KeyEvent.KEYCODE_DPAD_DOWN) {
                if (down) { view.showController(); swallowUp = k; }
                return true;
            }
        }
        if (k == KeyEvent.KEYCODE_DPAD_DOWN && e.getAction() == KeyEvent.ACTION_DOWN && skipMode != 0
                && !card.shown() && view.isControllerFullyVisible()) {
            // ↓ з нижнього ряду панелі — сховати панель, фокус на кнопку поверх відео (нижче нікуди)
            View f = getCurrentFocus();
            View row = view.findViewById(R.id.kino_row);
            if (f != null && inside(f, row)) {
                view.hideController();
                focusSkip();
                swallowUp = k;                                   // інакше відпускання знову показало б панель
                return true;
            }
        }
        if (skipMode != 0 && !card.shown() && !view.isControllerFullyVisible()) {
            // кнопка поверх відео: OK — натиснути, «Назад» (goBack) — сховати до кінця серії
            if (k == KeyEvent.KEYCODE_DPAD_CENTER || k == KeyEvent.KEYCODE_ENTER) {
                if (e.getAction() == KeyEvent.ACTION_UP) onSkip();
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

    private int swallowUp;

    private static boolean inside(View v, View parent) {
        for (android.view.ViewParent p = v.getParent(); p != null; p = p.getParent()) if (p == parent) return true;
        return false;
    }

    @Override
    public boolean dispatchTouchEvent(android.view.MotionEvent e) {
        lastKeyAt = SystemClock.elapsedRealtime();               // телефон: дотик — теж «людина тут», панель не ховаємо
        return super.dispatchTouchEvent(e);
    }

    @Override
    protected void onPause() {
        super.onPause();
        swallowUp = 0;                                           // відпускання могло піти вже не нам
    }

    /**
     * «Назад»: спершу закрити меню, тоді сховати панель (фокус перейде на кнопку поверх відео, якщо вона є),
     * тоді сховати кнопку до кінця серії, і лише потім — вийти з програвача.
     */
    private void goBack() {
        if (menuKind != 0) {
            closeMenu();
        } else if (view.isControllerFullyVisible()) {
            view.hideController();
        } else if (card.shown()) {
            keepVersion();
        } else if (skipMode != 0) {
            if (skipMode == 1) introDismissed = true; else nextDismissed = true;
            showSkip(0);
        } else finish();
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

    private void toast(String text) {
        Toast.makeText(this, text, Toast.LENGTH_SHORT).show();
    }

    // ── Помилки відтворення ─────────────────────────────────────────────────

    // Мережа: пробуємо ще через 3, 6, 12, 24, 30 с, потім — повідомлення з «Спробувати ще»
    private static final int[] BACKOFF = {3, 6, 12, 24, 30};
    private int errTries;
    private boolean reauth;                // уже оновлювали посилання на потік (токен) після 401/403
    private boolean videoChecked;          // доріжку з картинкою для цієї серії вже перевірили
    private boolean reloading;             // чекаємо нове посилання (load після 401/403)
    private final Runnable retryPrep = () -> { if (!closed && !this.problem) retryNow(); };

    private void retryNow() {
        if (switching) return;                                   // іде перехід на іншу серію — його load() уже летить
        if (reloading) load(n); else player.prepare();
    }

    private void failed(PlaybackException e) {
        if (switching) return;                                   // помилка старої серії, яку ось-ось замінимо
        int c = e.errorCode;
        if (isCodecError(c)) {
            Format f = e instanceof ExoPlaybackException && ((ExoPlaybackException) e).type == ExoPlaybackException.TYPE_RENDERER
                    ? ((ExoPlaybackException) e).rendererFormat : null;
            if (f != null && MimeTypes.isAudio(f.sampleMimeType) && !ffFirst) {
                h.post(this::noSound);                           // звук не розкодувався — хай спробує FFmpeg у програмі
                return;
            }
            if (f == null) f = player.getVideoFormat();
            diag("cant", c, e.getErrorCodeName());
            cantPlay(describe(f), false);
            return;
        }
        int http = httpCode(e);
        if (c == PlaybackException.ERROR_CODE_IO_BAD_HTTP_STATUS && (http == 401 || http == 403)) {
            if (reauth) { expired(); return; }                   // свіже посилання теж не пускають — вхід закінчився
            reauth = true;
            h.removeCallbacks(retryPrep);
            closeWs();
            keepAt = pos();                                      // після closeWs: він скидає keepAt
            reloading = true;
            load(n);                                             // той самий шлях, що й на старті: новий токен
            return;
        }
        plErr++;                        // несумісний кодек іде окремо («cant»), прострочене посилання — не помилка
        if (c / 1000 == 2 && !lan.isEmpty()) {                   // 2xxx — мережа, а грали з локальної адреси
            retryLan(e.getErrorCodeName());
            return;
        }
        backoff(e.getErrorCodeName());
    }

    /** Домашня адреса відповідає — повторюємо з неї. Мовчить, а звичайна відповідає — ми вже не вдома:
     *  переходимо на звичайну. Мовчать обидві (сайт саме перезапускається) — чекаємо, нічого не міняючи. */
    private void retryLan(String why) {
        String was = lan;
        Runnable again = () -> { if (stillBroken(was)) backoff(why); };
        Net.pingLan(was, again,
                () -> Net.pingPublic(() -> { if (stillBroken(was) && !leaveLan()) backoff(why); }, again));
    }

    /** Поки перевіряли мережу, програвач не закрили, не перемкнули серію і помилка ще та сама. */
    private boolean stillBroken(String was) {
        return !closed && !switching && was.equals(lan) && player.getPlayerError() != null;
    }

    /** Грали з локальної адреси, а вона зникла: кілька хвилин її не чіпаємо — звичайною з того ж місця. */
    private boolean leaveLan() {
        MediaItem item = player.getCurrentMediaItem();
        if (lan.isEmpty() || item == null || item.localConfiguration == null) return false;
        List<MediaItem.SubtitleConfiguration> subs = new ArrayList<>();
        for (MediaItem.SubtitleConfiguration s : item.localConfiguration.subtitleConfigurations)
            subs.add(s.buildUpon().setUri(Uri.parse(Net.viaPublic(lan, s.uri.toString()))).build());
        Uri url = Uri.parse(Net.viaPublic(lan, item.localConfiguration.uri.toString()));
        android.util.Log.w("KinoTV", "lan lost, switching to " + url.getHost());
        lan = "";
        Net.lanFailed();
        ignore(1500);                                            // довантаження — не «зависання»
        player.setMediaItem(item.buildUpon().setUri(url).setSubtitleConfigurations(subs).build(), player.getCurrentPosition());
        player.prepare();                                        // ▶/⏸ і кімнату не чіпаємо
        return true;
    }

    /** why — технічна причина (назва помилки): лише в журнал, людям — словами. */
    private void backoff(String why) {
        android.util.Log.w("KinoTV", "playback error: " + why + " (try " + errTries + ")");
        if (errTries < BACKOFF.length) {
            int sec = BACKOFF[errTries++];
            toast("Відео не вантажиться — пробую ще через " + sec + " с…");
            h.removeCallbacks(retryPrep);
            h.postDelayed(retryPrep, sec * 1000L);
            return;
        }
        showProblem("Відео не завантажується.\nПеревір інтернет і Tailscale на цьому пристрої.",
                "🔄 Спробувати ще раз", () -> {
                    hideProblem();
                    errTries = 0;
                    retryNow();
                    resync(true);
                }, null, null);
    }

    private static boolean isCodecError(int c) {
        return c == PlaybackException.ERROR_CODE_DECODER_INIT_FAILED
                || c == PlaybackException.ERROR_CODE_DECODING_FAILED
                || c == PlaybackException.ERROR_CODE_DECODING_FORMAT_UNSUPPORTED
                || c == PlaybackException.ERROR_CODE_DECODING_FORMAT_EXCEEDS_CAPABILITIES
                || c == PlaybackException.ERROR_CODE_PARSING_CONTAINER_MALFORMED
                || c == PlaybackException.ERROR_CODE_PARSING_MANIFEST_MALFORMED
                || c == PlaybackException.ERROR_CODE_PARSING_CONTAINER_UNSUPPORTED
                || c == PlaybackException.ERROR_CODE_PARSING_MANIFEST_UNSUPPORTED;
    }

    private static int httpCode(Throwable t) {
        for (int i = 0; t != null && i < 6; i++, t = t.getCause())
            if (t instanceof HttpDataSource.InvalidResponseCodeException)
                return ((HttpDataSource.InvalidResponseCodeException) t).responseCode;
        return 0;
    }

    /** Є доріжка з картинкою, але жодна не грає (пристрій не вміє кодек) — звук ішов би по чорному екрану. */
    private void checkVideo(Tracks tracks) {
        if (videoChecked || problem || tracks.isEmpty()) return;
        Format vf = null;
        boolean ok = false;
        for (Tracks.Group g : tracks.getGroups()) {
            if (g.getType() != C.TRACK_TYPE_VIDEO) continue;
            if (vf == null && g.length > 0) vf = g.getTrackFormat(0);
            if (g.isSelected()) ok = true;
        }
        if (vf == null) return;                                  // картинки в цьому файлі нема взагалі
        videoChecked = true;
        if (ok) return;
        diag("cant", 0, "novideo");
        cantPlay(describe(vf), true);
    }

    private void cantPlay(String what, boolean audioOk) {
        showProblem("Цей пристрій не може показати це відео" + (what.isEmpty() ? "" : " (" + what + ")")
                        + ".\nУ VLC воно має піти.",
                "📺 Відкрити у VLC", () -> { if (src != null) MainActivity.openVlc(this, src); },
                audioOk ? "🎧 Лише звук" : null, () -> {
                    hideProblem();
                    resync(true);
                });
    }

    /** «H.265, 3840×2160, HDR10» — що саме не тягне. */
    private static String describe(Format f) {
        if (f == null) return "";
        List<String> p = new ArrayList<>();
        String m = f.sampleMimeType == null ? "" : f.sampleMimeType;
        String name;
        switch (m) {
            case MimeTypes.VIDEO_H265: name = "H.265"; break;
            case MimeTypes.VIDEO_H264: name = "H.264"; break;
            case MimeTypes.VIDEO_AV1: name = "AV1"; break;
            case MimeTypes.VIDEO_VP9: name = "VP9"; break;
            case MimeTypes.VIDEO_DOLBY_VISION: name = "Dolby Vision"; break;
            case MimeTypes.VIDEO_MPEG2: name = "MPEG-2"; break;
            case MimeTypes.VIDEO_VC1: name = "VC-1"; break;
            case MimeTypes.AUDIO_AC3: name = "AC3"; break;
            case MimeTypes.AUDIO_E_AC3: name = "E-AC3"; break;
            case MimeTypes.AUDIO_DTS: name = "DTS"; break;
            case MimeTypes.AUDIO_DTS_HD: name = "DTS-HD"; break;
            case MimeTypes.AUDIO_TRUEHD: name = "TrueHD"; break;
            default: name = m.replaceFirst("^(video|audio)/", "");
        }
        if (!name.isEmpty()) p.add(name);
        if (f.width > 0 && f.height > 0) p.add(f.width + "×" + f.height);
        if (f.colorInfo != null && f.colorInfo.colorTransfer == C.COLOR_TRANSFER_ST2084) p.add("HDR10");
        else if (f.colorInfo != null && f.colorInfo.colorTransfer == C.COLOR_TRANSFER_HLG) p.add("HLG");
        return android.text.TextUtils.join(", ", p);
    }

    // ── Повідомлення посеред екрана (з кнопками для пульта) ──────────────────

    private LinearLayout problemBox;
    private TextView problemText;
    private Button problemA, problemB;
    private boolean problem;               // показане повідомлення: у себе пауза, кімнату не доганяємо

    private View problemPanel() {
        problemBox = new LinearLayout(this);
        problemBox.setOrientation(LinearLayout.VERTICAL);
        problemBox.setGravity(Gravity.CENTER_HORIZONTAL);
        GradientDrawable bgd = new GradientDrawable();
        bgd.setCornerRadius(dp(16));
        bgd.setColor(0xEE16161C);
        problemBox.setBackground(bgd);
        problemBox.setPadding(dp(36), dp(28), dp(36), dp(28));
        problemText = new TextView(this);
        problemText.setTextColor(Color.WHITE);
        problemText.setTextSize(TypedValue.COMPLEX_UNIT_SP, 22);
        problemText.setGravity(Gravity.CENTER);
        problemText.setMaxWidth(dp(560));
        problemBox.addView(problemText);
        problemA = overlayButton();
        problemB = overlayButton();
        problemA.setId(View.generateViewId());
        problemB.setId(View.generateViewId());
        problemA.setNextFocusUpId(problemA.getId());            // фокус не тікає з повідомлення
        problemB.setNextFocusDownId(problemB.getId());
        LinearLayout.LayoutParams bl = new LinearLayout.LayoutParams(-2, -2);
        bl.topMargin = dp(20);
        problemBox.addView(problemA, bl);
        LinearLayout.LayoutParams bl2 = new LinearLayout.LayoutParams(-2, -2);
        bl2.topMargin = dp(12);
        problemBox.addView(problemB, bl2);
        TextView hint = new TextView(this);
        hint.setText("«Назад» — вийти з програвача");
        hint.setTextColor(0xFF9A9AA6);
        hint.setTextSize(TypedValue.COMPLEX_UNIT_SP, 15);
        LinearLayout.LayoutParams hl = new LinearLayout.LayoutParams(-2, -2);
        hl.topMargin = dp(18);
        problemBox.addView(hint, hl);
        problemBox.setVisibility(View.GONE);
        return problemBox;
    }

    private void showProblem(String msg, String aText, Runnable a, String bText, Runnable b) {
        if (closed) return;
        problem = true;
        hideHint();
        h.removeCallbacks(retryPrep);
        showSkip(0);
        ignore(1000);
        setPlaying(false);                                       // пауза лише в себе — у кімнату не шлемо
        speed(base());
        closeMenu();
        view.hideController();
        view.setUseController(false);
        problemText.setText(msg);
        problemA.setText(aText);
        problemA.setVisibility(View.VISIBLE);
        problemA.setOnClickListener(v -> a.run());
        problemB.setVisibility(bText != null ? View.VISIBLE : View.GONE);
        if (bText != null) {
            problemB.setText(bText);
            problemB.setOnClickListener(v -> b.run());
        }
        problemBox.setVisibility(View.VISIBLE);
        problemA.requestFocus();
    }

    private void hideProblem() {
        problem = false;
        problemBox.setVisibility(View.GONE);
        view.setUseController(!inPip());
        view.requestFocus();
    }

    /** Знову як у кімнаті (після повідомлення чи повернення); сам(-а) — play лише якщо так просили. */
    private void resync(boolean playAlone) {
        if (closed || problem || bg) return;
        if (st != null) apply("resume");
        else if (ws == null && playAlone) setPlaying(true);
    }

    // ── Вхід закінчився ─────────────────────────────────────────────────────

    private void expired() {
        if (closed) return;
        Toast.makeText(getApplicationContext(), "Вхід закінчився — увійди ще раз", Toast.LENGTH_LONG).show();
        shutdown();
        startActivity(new Intent(this, MainActivity.class).putExtra(MainActivity.EXTRA_RELOGIN, true)
                .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP | Intent.FLAG_ACTIVITY_SINGLE_TOP));
        finish();
    }

    // ── Життєвий цикл ───────────────────────────────────────────────────────
    // Екран заблокували / вийшли на хвилинку: лише в себе пауза, кімната й з'єднання лишаються,
    // а коли повернулись — доганяємо кімнату. Іншим паузу не шлемо. Закрили програвач — усе звільняємо.

    private boolean bg, started;
    private long leftPipAt;
    private static final long BG_QUIT_MS = 15 * 60_000L;   // довго не повертались і не грає — виходимо з кімнати
    private final Runnable bgQuit = () -> { if (!closed) { shutdown(); finish(); } };

    @Override
    protected void onStart() {
        super.onStart();
        started = true;
        h.removeCallbacks(bgQuit);
        if (!bg || closed) return;
        leaveBg();
        hideBars();
        // поки нас не було, повтор після помилки мережі скасували — пробуємо одразу
        if (!problem && (reloading || player.getPlaybackState() == Player.STATE_IDLE && player.getMediaItemCount() > 0))
            retryNow();
        if (problem) return;
        if (st != null && !roomShared) {
            // у кімнаті сам: сервер «грав» без нас — не перескакуємо вперед, а лишаємось на паузі там, де були,
            // і кажемо це серверу; ▶ — і далі звідси
            if (st.playing) local("pause");
            else if (Math.abs(pos() - expected()) > 1) local("seek");
            return;
        }
        resync(false);                                           // є інші — доганяємо їх
    }

    /**
     * Знову на екрані (або ▶ з екрана блокування): синхронізація й пінг. Автовихід (bgQuit) тут не чіпаємо:
     * поки екран не видно, його ставить/знімає onPlayWhenReadyChanged, а знімає остаточно onStart.
     */
    private void leaveBg() {
        bg = false;
        h.removeCallbacks(tick);
        h.postDelayed(tick, 1000);
        h.removeCallbacks(pinger);
        if (open) h.post(pinger);                                // ще не відкрилось — onOpen почне сам, після «hello»
    }

    @Override
    protected void onSaveInstanceState(Bundle out) {
        super.onSaveInstanceState(out);
        if (src == null) return;                                 // ще нічого не відкрили — досить того, з чим запускали
        out.putInt("iid", iid);
        out.putInt("n", n);
    }

    @Override
    protected void onStop() {
        super.onStop();
        started = false;
        if (closed) return;
        if (isFinishing() || SystemClock.elapsedRealtime() - leftPipAt < 1500) {   // вийшли / закрили віконце
            shutdown();
            if (!isFinishing()) finish();
            return;
        }
        if (inPip()) return;                                     // віконце на заблокованому екрані — хай грає
        savePos(true);
        bg = true;
        ignore(1000);
        setPlaying(false);
        speed(base());
        h.removeCallbacks(tick);
        h.removeCallbacks(pinger);                               // не «дивиться» для сервера, телефон не будимо
        h.removeCallbacks(retryPrep);
        h.removeCallbacks(bgQuit);
        h.postDelayed(bgQuit, BG_QUIT_MS);
    }

    @Override
    protected void onDestroy() {
        shutdown();
        super.onDestroy();
    }

    private void shutdown() {
        if (closed) return;
        savePos(true);
        flushSeek();                                             // перемотав і одразу вийшов — кімната теж дізнається
        flushStalls();                                           // що назбиралось — поки з'єднання ще живе
        closed = true;
        androidx.media3.exoplayer.upstream.DefaultBandwidthMeter.getSingletonInstance(this).removeEventListener(meter);
        if (speedDialog != null) speedDialog.dismiss();
        if (lanDialog != null) lanDialog.dismiss();
        h.removeCallbacksAndMessages(null);
        closeWs();
        if (session != null) session.release();
        player.release();
    }
}
