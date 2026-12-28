package ua.ozu.kinotv;

import android.app.Activity;
import android.graphics.Color;
import android.graphics.drawable.GradientDrawable;
import android.graphics.drawable.StateListDrawable;
import android.util.TypedValue;
import android.view.View;
import android.widget.Button;
import android.widget.LinearLayout;
import android.widget.TextView;

/** Підказка поверх відео «Інтернет не встигає»: дві кнопки, пульт ходить між ними ←/→. */
final class SpeedCard {
    private final Activity a;
    final LinearLayout box;
    private final TextView title, line;
    private final Button swap, keep;

    SpeedCard(Activity a) {
        this.a = a;
        box = new LinearLayout(a);
        box.setOrientation(LinearLayout.VERTICAL);
        box.setPadding(dp(16), dp(14), dp(16), dp(14));
        box.setBackground(shape(0xD10E1013, 0, 0, 14));
        box.setClickable(true);                              // дотик по картці не йде у відео під нею
        title = text(17, Color.WHITE);
        title.setTypeface(android.graphics.Typeface.DEFAULT_BOLD);
        line = text(14, 0xFFD3D7DE);
        box.addView(title, new LinearLayout.LayoutParams(-2, -2));   // типово тут ширина «як у картки» — тексти обрізались би по кнопці
        box.addView(line, new LinearLayout.LayoutParams(-2, -2));
        LinearLayout row = new LinearLayout(a);
        swap = button(0xFFC6F062, 0xFF111111, 0);
        keep = button(Color.TRANSPARENT, Color.WHITE, 0x66FFFFFF);
        LinearLayout.LayoutParams first = new LinearLayout.LayoutParams(-2, dp(44));
        first.rightMargin = dp(10);
        row.addView(swap, first);
        row.addView(keep, new LinearLayout.LayoutParams(-2, dp(44)));
        LinearLayout.LayoutParams p = new LinearLayout.LayoutParams(-2, -2);
        p.topMargin = dp(12);
        box.addView(row, p);
        box.setVisibility(View.GONE);
    }

    private int dp(int v) {
        return Math.round(v * a.getResources().getDisplayMetrics().density);
    }

    private GradientDrawable shape(int color, int stroke, int strokeDp, int radius) {
        GradientDrawable d = new GradientDrawable();
        d.setCornerRadius(dp(radius));
        d.setColor(color);
        if (strokeDp > 0) d.setStroke(dp(strokeDp), stroke);
        return d;
    }

    private TextView text(int sp, int color) {
        TextView t = new TextView(a);
        t.setTextSize(TypedValue.COMPLEX_UNIT_SP, sp);
        t.setTextColor(color);
        t.setMaxWidth(dp(360));
        return t;
    }

    private Button button(int fill, int textColor, int border) {
        Button b = new Button(a);
        b.setId(View.generateViewId());
        b.setAllCaps(false);
        b.setTextSize(TypedValue.COMPLEX_UNIT_SP, 14);
        if (border == 0) b.setTypeface(android.graphics.Typeface.DEFAULT_BOLD);
        b.setTextColor(textColor);
        StateListDrawable bg = new StateListDrawable();
        bg.addState(new int[]{android.R.attr.state_focused}, shape(fill, Color.WHITE, 3, 10));
        bg.addState(new int[]{}, shape(fill, border, border == 0 ? 0 : 1, 10));
        b.setBackground(bg);
        b.setStateListAnimator(null);
        b.setMinWidth(0);
        b.setMinimumWidth(0);
        b.setPadding(dp(16), 0, dp(16), 0);
        b.setFocusable(true);
        b.setNextFocusUpId(b.getId());
        b.setNextFocusDownId(androidx.media3.ui.R.id.exo_progress);   // з панеллю — вниз на смугу перемотки
        return b;
    }

    /** swapText == null — легшої версії нема: лише текст і «Зрозуміло». */
    void show(String head, String body, String swapText, Runnable onSwap, Runnable onKeep) {
        title.setText(head);
        line.setText(body);
        swap.setVisibility(swapText != null ? View.VISIBLE : View.GONE);
        swap.setText(swapText);
        swap.setOnClickListener(v -> onSwap.run());
        keep.setText(swapText != null ? "Лишити" : "Зрозуміло");
        keep.setOnClickListener(v -> onKeep.run());
        box.setVisibility(View.VISIBLE);
    }

    void hide() {
        box.setVisibility(View.GONE);
    }

    /** Куди пульт іде з панелі вгору, поки картка на екрані. */
    int keepId() {
        return keep.getId();
    }

    boolean shown() {
        return box.getVisibility() == View.VISIBLE;
    }

    boolean hasFocus() {
        return box.hasFocus();
    }

    /** Фокус завжди на безпечну кнопку: випадкове OK нічого не перемкне. */
    void focus() {
        keep.post(keep::requestFocus);
    }

    void move(boolean left) {
        if (left && swap.getVisibility() == View.VISIBLE) swap.requestFocus();
        else if (!left) keep.requestFocus();
    }
}
