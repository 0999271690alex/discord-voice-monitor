package ua.ozu.kinotv;

import android.app.Activity;
import android.app.PendingIntent;
import android.content.ActivityNotFoundException;
import android.content.BroadcastReceiver;
import android.content.Context;
import android.content.Intent;
import android.content.IntentFilter;
import android.content.pm.PackageInstaller;
import android.net.Uri;
import android.os.Build;
import android.provider.Settings;

import java.io.File;
import java.io.FileInputStream;
import java.io.FileOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.io.OutputStream;

import okhttp3.Call;
import okhttp3.Callback;
import okhttp3.Response;
import okhttp3.ResponseBody;

/**
 * Оновлення програми з сервера: скачати /tv.apk і віддати системі на встановлення (PackageInstaller).
 * Система сама спитає «Оновити?»; прогрес і вхід зберігаються, бо підпис той самий.
 */
final class Updater {
    interface Msg { void on(String text, boolean done); }

    private static final String ACTION = "ua.ozu.kinotv.INSTALL_RESULT";
    private static BroadcastReceiver receiver;
    private static boolean busy;

    private Updater() {}

    /** Відповідь системи після commit(): треба підтвердження користувача, успіх або помилка. */
    static void register(Activity a, Msg msg) {
        receiver = new BroadcastReceiver() {
            @Override
            public void onReceive(Context c, Intent i) {
                int st = i.getIntExtra(PackageInstaller.EXTRA_STATUS, -999);
                if (st == PackageInstaller.STATUS_PENDING_USER_ACTION) {
                    Intent confirm = i.getParcelableExtra(Intent.EXTRA_INTENT);
                    if (confirm != null) {
                        msg.on("Підтверди встановлення у вікні системи…", false);
                        try {
                            a.startActivity(confirm.addFlags(Intent.FLAG_ACTIVITY_NEW_TASK));
                        } catch (ActivityNotFoundException e) {
                            busy = false;
                            msg.on("Система не показала вікно встановлення.", true);
                        }
                    }
                    return;
                }
                busy = false;
                if (st == PackageInstaller.STATUS_SUCCESS) msg.on("Готово! Програма перезапуститься.", true);
                else if (st == PackageInstaller.STATUS_FAILURE_ABORTED) msg.on("Скасовано. Можна натиснути ще раз.", true);
                else msg.on("Не вийшло встановити: " + i.getStringExtra(PackageInstaller.EXTRA_STATUS_MESSAGE), true);
            }
        };
        IntentFilter f = new IntentFilter(ACTION);
        if (Build.VERSION.SDK_INT >= 33) a.registerReceiver(receiver, f, Context.RECEIVER_NOT_EXPORTED);
        else a.registerReceiver(receiver, f);
    }

    static void unregister(Activity a) {
        if (receiver == null) return;
        try {
            a.unregisterReceiver(receiver);
        } catch (IllegalArgumentException ignored) {
        }
        receiver = null;
    }

    static void start(Activity a, Msg msg) {
        if (busy) return;
        // Android 8+: програмі треба дозвіл «встановлювати невідомі програми» — один раз
        if (Build.VERSION.SDK_INT >= 26 && !a.getPackageManager().canRequestPackageInstalls()) {
            msg.on("Дозволь «Кінозалу» встановлювати програми, повернись і натисни «Оновити» ще раз.", true);
            try {
                a.startActivity(new Intent(Settings.ACTION_MANAGE_UNKNOWN_APP_SOURCES,
                        Uri.parse("package:" + a.getPackageName())));
                return;
            } catch (ActivityNotFoundException e) {
                // на деяких телевізорах цього екрана нема — система спитає сама під час встановлення
            }
        }
        busy = true;
        msg.on("Скачую…", false);
        File out = new File(a.getCacheDir(), "update.apk");
        Net.HTTP.newCall(Net.req("/tv.apk").get().build()).enqueue(new Callback() {
            @Override
            public void onFailure(Call call, IOException e) {
                busy = false;
                msg.on("Не вийшло скачати — Tailscale увімкнено?", true);
            }

            @Override
            public void onResponse(Call call, Response r) {
                try (ResponseBody b = r.body()) {
                    if (!r.isSuccessful()) throw new IOException("сервер відповів " + r.code());
                    long total = b.contentLength(), got = 0;
                    int last = -1;
                    try (InputStream in = b.byteStream(); OutputStream o = new FileOutputStream(out)) {
                        byte[] buf = new byte[64 * 1024];
                        for (int k; (k = in.read(buf)) > 0; ) {
                            o.write(buf, 0, k);
                            got += k;
                            int pct = total > 0 ? (int) (100 * got / total) : -1;
                            if (pct != last && pct % 5 == 0) {
                                last = pct;
                                msg.on("Скачую… " + pct + "%", false);
                            }
                        }
                    }
                    msg.on("Встановлюю…", false);
                    install(a, out);
                } catch (Exception e) {
                    busy = false;
                    msg.on("Не вийшло: " + e.getMessage(), true);
                }
            }
        });
    }

    private static void install(Context c, File apk) throws IOException {
        PackageInstaller pi = c.getPackageManager().getPackageInstaller();
        PackageInstaller.SessionParams p = new PackageInstaller.SessionParams(PackageInstaller.SessionParams.MODE_FULL_INSTALL);
        p.setAppPackageName(c.getPackageName());
        int id = pi.createSession(p);
        try (PackageInstaller.Session s = pi.openSession(id)) {
            try (InputStream in = new FileInputStream(apk); OutputStream o = s.openWrite("kino", 0, apk.length())) {
                byte[] buf = new byte[64 * 1024];
                for (int k; (k = in.read(buf)) > 0; ) o.write(buf, 0, k);
                s.fsync(o);
            }
            Intent i = new Intent(ACTION).setPackage(c.getPackageName());
            int flags = PendingIntent.FLAG_UPDATE_CURRENT | (Build.VERSION.SDK_INT >= 31 ? PendingIntent.FLAG_MUTABLE : 0);
            s.commit(PendingIntent.getBroadcast(c, id, i, flags).getIntentSender());
        }
    }
}
