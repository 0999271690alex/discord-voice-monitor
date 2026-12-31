package ua.ozu.kinotv;

import static org.junit.Assert.assertEquals;

import org.junit.Test;

public class BackoffTest {
    @Test
    public void backoffGrowsAndResets() {
        Backoff b = new Backoff();
        assertEquals(1_000 + 15_000, b.failed(1_000));
        assertEquals(20_000 + 30_000, b.failed(20_000));
        assertEquals(60_000 + 60_000, b.failed(60_000));
        assertEquals(130_000 + 60_000, b.failed(130_000));            // стеля
        b.succeeded(200_000);                                         // лише 10 с після паузи — ще не скидаємо
        assertEquals(210_000 + 60_000, b.failed(210_000));
        b.succeeded(270_000 + 60_000);                                // хвилину тримались
        assertEquals(400_000 + 15_000, b.failed(400_000));
    }
}
