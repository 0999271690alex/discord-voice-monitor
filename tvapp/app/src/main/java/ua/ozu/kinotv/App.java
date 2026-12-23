package ua.ozu.kinotv;

import android.app.Application;

/** Лише щоб перехоплювач падінь стояв раніше за будь-яку Activity. */
public class App extends Application {
    @Override
    public void onCreate() {
        super.onCreate();
        Crash.install(this);
    }
}
