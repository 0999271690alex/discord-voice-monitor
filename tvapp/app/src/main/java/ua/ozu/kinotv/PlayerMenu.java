package ua.ozu.kinotv;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.util.TypedValue;
import android.view.Gravity;
import android.view.KeyEvent;
import android.view.View;
import android.view.ViewGroup;
import android.widget.FrameLayout;
import android.widget.ImageView;
import android.widget.LinearLayout;
import android.widget.ScrollView;
import android.widget.TextView;

import java.util.List;

/**
 * Наше меню над панеллю програвача (⚙, субтитри, озвучка): список рядків у тому ж вікні — без PopupWindow і діалогів.
 * Дотик повз меню його закриває; пульт ходить лише по рядках.
 */
final class PlayerMenu {
    static final class Row {
        String title, hint, value;
        boolean checked;
        Runnable action;
        int valueColor = LIME;

        Row(String title, String hint, String value, boolean checked, Runnable action) {
            this.title = title;
            this.hint = hint;
            this.value = value;
            this.checked = checked;
            this.action = action;
        }
    }

    private static final int LIME = 0xFFC6F062;
    private final Activity a;
    final FrameLayout layer;                         // на весь екран: дотик повз меню
    private final LinearLayout list;
    private final ScrollView scroll;

    PlayerMenu(Activity a, Runnable dismiss) {
        this.a = a;
        layer = new FrameLayout(a);
        layer.setOnClickListener(v -> dismiss.run());
        layer.setFocusable(false);
        layer.setVisibility(View.GONE);
        list = new LinearLayout(a);
        list.setOrientation(LinearLayout.VERTICAL);
        list.setPadding(dp(4), dp(4), dp(4), dp(4));
        scroll = new ScrollView(a);
        GradientDrawable bg = new GradientDrawable();
        bg.setCornerRadius(dp(14));
        bg.setColor(0xD10E1013);
        scroll.setBackground(bg);
        scroll.setClickable(true);
        scroll.setFocusable(false);
        scroll.addView(list, new ScrollView.LayoutParams(-1, -2));
        layer.addView(scroll, new FrameLayout.LayoutParams(dp(330), -2, Gravity.BOTTOM | Gravity.END));
    }

    private int dp(int v) {
        return Math.round(v * a.getResources().getDisplayMetrics().density);
    }

    /** Відступи меню від краю екрана (панель і вирізи камери). Зверху теж — довгий список прокручується. */
    void margins(int top, int right, int bottom) {
        FrameLayout.LayoutParams p = (FrameLayout.LayoutParams) scroll.getLayoutParams();
        p.setMargins(0, top, right, bottom);
        scroll.setLayoutParams(p);
    }

    boolean isOpen() {
        return layer.getVisibility() == View.VISIBLE;
    }

    void close() {
        layer.setVisibility(View.GONE);
        list.removeAllViews();
    }

    /** Показати (чи перемалювати) рядки; фокус — на focus-му. */
    void show(List<Row> rows, int focus) {
        list.removeAllViews();
        for (Row r : rows) list.addView(row(r), new LinearLayout.LayoutParams(-1, -2));
        layer.setVisibility(View.VISIBLE);
        if (rows.isEmpty()) return;
        View f = list.getChildAt(Math.max(0, Math.min(focus, rows.size() - 1)));
        f.post(f::requestFocus);                     // щойно доданий рядок ще без розмірів
    }

    /** Номер рядка з фокусом, -1 — нема. */
    int focused() {
        for (int i = 0; i < list.getChildCount(); i++) if (list.getChildAt(i).hasFocus()) return i;
        return -1;
    }

    /** Стрілки пульта — лише по рядках, фокус із меню не тікає. */
    boolean arrows(KeyEvent e) {
        int k = e.getKeyCode();
        if (k != KeyEvent.KEYCODE_DPAD_UP && k != KeyEvent.KEYCODE_DPAD_DOWN
                && k != KeyEvent.KEYCODE_DPAD_LEFT && k != KeyEvent.KEYCODE_DPAD_RIGHT) return false;
        if (e.getAction() != KeyEvent.ACTION_DOWN || list.getChildCount() == 0) return true;
        if (k == KeyEvent.KEYCODE_DPAD_LEFT || k == KeyEvent.KEYCODE_DPAD_RIGHT) return true;
        int i = focused();
        int to = i < 0 ? 0 : Math.max(0, Math.min(list.getChildCount() - 1, i + (k == KeyEvent.KEYCODE_DPAD_UP ? -1 : 1)));
        list.getChildAt(to).requestFocus();
        return true;
    }

    private TextView text(String s, int sp, int color, boolean bold) {
        TextView t = new TextView(a);
        t.setText(s);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp);
        t.setTextColor(color);
        if (bold) t.setTypeface(android.graphics.Typeface.DEFAULT_BOLD);
        return t;
    }

    private View row(Row r) {
        LinearLayout row = new LinearLayout(a);
        row.setOrientation(LinearLayout.HORIZONTAL);
        row.setGravity(Gravity.CENTER_VERTICAL);
        row.setMinimumHeight(dp(48));
        row.setPadding(dp(14), dp(8), dp(14), dp(8));
        GradientDrawable idle = new GradientDrawable();
        idle.setCornerRadius(dp(10));
        idle.setColor(Color.TRANSPARENT);
        GradientDrawable focus = new GradientDrawable();
        focus.setCornerRadius(dp(10));
        focus.setColor(0x29FFFFFF);
        focus.setStroke(dp(3), Color.WHITE);
        StateListDrawable bg = new StateListDrawable();
        bg.addState(new int[]{android.R.attr.state_focused}, focus);
        bg.addState(new int[]{android.R.attr.state_pressed}, focus);
        bg.addState(new int[]{}, idle);
        row.setBackground(bg);
        row.setFocusable(true);
        row.setClickable(true);
        row.setSelected(r.checked);
        row.setOnClickListener(v -> r.action.run());

        LinearLayout left = new LinearLayout(a);
        left.setOrientation(LinearLayout.VERTICAL);
        left.addView(text(r.title, 16, Color.WHITE, true));
        if (r.hint != null) left.addView(text(r.hint, 12, 0xFFD3D7DE, false));
        row.addView(left, new LinearLayout.LayoutParams(0, -2, 1));
        if (r.value != null) {
            TextView v = text(r.value, 15, r.valueColor, false);
            LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(-2, -2);
            p.leftMargin = dp(10);
            row.addView(v, p);
        }
        if (r.checked) {
            ImageView c = new ImageView(a);
            c.setImageResource(R.drawable.ic_kino_check);
            c.setContentDescription(null);            // «обрано» вже каже сам рядок (setSelected)
            LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(-2, -2);
            p.leftMargin = dp(10);
            row.addView(c, p);
        }
        return row;
    }
}
