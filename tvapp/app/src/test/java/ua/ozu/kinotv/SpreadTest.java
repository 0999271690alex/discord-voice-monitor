package ua.ozu.kinotv;

import static org.junit.Assert.assertArrayEquals;
import static org.junit.Assert.assertEquals;
import static org.junit.Assert.assertTrue;
import static org.junit.Assert.fail;

import org.junit.Test;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.io.InputStream;
import java.net.InetAddress;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Collections;
import java.util.List;
import java.util.Random;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicLong;

/** Розподіл діапазонів між адресами: склеєне має збігатися байт у байт, погана адреса не має зупиняти. */
public class SpreadTest {
    private static final int MB = Spread.CHUNK;
    private static final byte[] FILE = new byte[7 * MB + 12_345];

    static {
        new Random(1).nextBytes(FILE);
    }

    private enum Mode { OK, DEAD, ERROR, STALL_MIDWAY, SHORT, NO_RANGE, FORBIDDEN, OTHER_SIZE }

    private static final class FakeLane extends Spread.Lane {
        final Mode mode;
        final int delayPer64k;                         // мс
        final AtomicInteger calls = new AtomicInteger();
        final AtomicLong served = new AtomicLong();
        volatile int cancelled;

        FakeLane(Mode mode, int delayPer64k) {
            this.mode = mode;
            this.delayPer64k = delayPer64k;
        }

        @Override
        Spread.Call call(long from, long to) {
            calls.incrementAndGet();
            return new Spread.Call() {
                volatile boolean stop;

                private void nap(long ms) throws IOException {
                    long end = System.currentTimeMillis() + ms;
                    do {
                        if (stop) throw new IOException("canceled");
                        try {
                            Thread.sleep(Math.min(5, ms));
                        } catch (InterruptedException e) {
                            throw new IOException(e);
                        }
                    } while (System.currentTimeMillis() < end);
                }

                @Override
                public Spread.Reply execute() throws IOException {
                    if (mode == Mode.DEAD) nap(60_000);
                    if (mode == Mode.ERROR) throw new IOException("connection refused");
                    nap(5);
                    Spread.Reply r = new Spread.Reply();
                    r.code = mode == Mode.NO_RANGE ? 200 : mode == Mode.FORBIDDEN ? 403 : 206;
                    long last = Math.min(to, FILE.length - 1);
                    long size = mode == Mode.OTHER_SIZE ? FILE.length + 5 : FILE.length;
                    r.contentRange = "bytes " + from + "-" + last + "/" + size;
                    r.headers = Collections.emptyMap();
                    InputStream data = new ByteArrayInputStream(FILE, (int) from, (int) (last - from + 1));
                    r.body = new InputStream() {
                        long sent;

                        @Override
                        public int read() throws IOException {
                            return data.read();
                        }

                        @Override
                        public int read(byte[] b, int off, int len) throws IOException {
                            if (mode == Mode.STALL_MIDWAY && sent >= 100_000) nap(60_000);
                            if (mode == Mode.SHORT && sent >= 100_000) return -1;
                            if (delayPer64k > 0) nap(delayPer64k);
                            int n = data.read(b, off, Math.min(len, 64 * 1024));
                            if (n > 0) {
                                sent += n;
                                served.addAndGet(n);
                            }
                            return n;
                        }
                    };
                    return r;
                }

                @Override
                public void cancel() {
                    cancelled++;
                    stop = true;
                }
            };
        }
    }

    private static Spread spread(long position, long length, AtomicLong got, Spread.Lane... lanes) {
        Spread s = new Spread(new ArrayList<>(Arrays.asList(lanes)), position, length, n -> got.addAndGet(n));
        s.stallMs = 150;
        s.slowMs = 100;
        s.giveUpMs = 3_000;
        return s;
    }

    private static byte[] drain(Spread s) throws IOException {
        ByteArrayOutputStream out = new ByteArrayOutputStream();
        byte[] buf = new byte[37_000];
        int n;
        while ((n = s.read(buf, 0, buf.length)) >= 0) out.write(buf, 0, n);
        s.close();
        return out.toByteArray();
    }

    private static long check(long position, long length, Spread.Lane... lanes) throws IOException {
        AtomicLong got = new AtomicLong();
        Spread s = spread(position, length, got, lanes);
        long t = System.currentTimeMillis();
        assertEquals(FILE.length, s.open());
        int end = (int) (length < 0 ? FILE.length : Math.min(FILE.length, position + length));
        assertArrayEquals(Arrays.copyOfRange(FILE, (int) position, end), drain(s));
        assertTrue("stalled", System.currentTimeMillis() - t < 2_500);
        return got.get();
    }

    @Test
    public void wholeFileAndTails() throws IOException {
        for (long[] p : new long[][]{{0, -1}, {1, -1}, {MB - 1, -1}, {3L * MB + 7, -1}, {FILE.length - 5, -1},
                {100, 2L * MB}, {0, MB}, {5, 1}, {0, 100L * MB}}) {
            check(p[0], p[1], new FakeLane(Mode.OK, 0), new FakeLane(Mode.OK, 0), new FakeLane(Mode.OK, 0));
        }
    }

    @Test
    public void fasterLaneTakesMore() throws IOException {
        FakeLane fast = new FakeLane(Mode.OK, 1), slow = new FakeLane(Mode.OK, 8);
        check(0, -1, fast, slow);
        assertTrue(fast.served.get() + " vs " + slow.served.get(), fast.served.get() > 2 * slow.served.get());
    }

    @Test
    public void deadLaneDoesNotStall() throws IOException {
        FakeLane dead = new FakeLane(Mode.DEAD, 0);
        check(0, -1, dead, new FakeLane(Mode.OK, 1), new FakeLane(Mode.OK, 1));
        assertTrue(dead.calls.get() <= 1);
        assertTrue(dead.downUntil > 0);
    }

    @Test
    public void failingLanesRetriedElsewhere() throws IOException {
        for (Mode m : new Mode[]{Mode.ERROR, Mode.STALL_MIDWAY, Mode.SHORT}) {
            check(0, -1, new FakeLane(m, 0), new FakeLane(Mode.OK, 1), new FakeLane(Mode.OK, 1));
        }
    }

    @Test
    public void verySlowLaneIsHedged() throws IOException {
        FakeLane ok = new FakeLane(Mode.OK, 2), crawl = new FakeLane(Mode.OK, 120);
        ok.rate = 30_000;
        long wire = check(0, -1, crawl, ok);
        assertTrue("extra data " + wire, wire < FILE.length + 2L * MB);
    }

    @Test
    public void equallySlowLanesDoNotDuplicate() throws IOException {
        // мережа просто повільна: кожен діапазон довший за slowMs, але зайвого не качаємо
        long wire = check(0, 3L * MB, new FakeLane(Mode.OK, 12), new FakeLane(Mode.OK, 12), new FakeLane(Mode.OK, 12));
        assertEquals(3L * MB, wire);
    }

    private static IOException openFails(Spread.Lane... lanes) {
        Spread s = spread(0, -1, new AtomicLong(), lanes);
        try {
            s.open();
            drain(s);
            fail("expected failure");
            return null;
        } catch (IOException e) {
            s.close();
            return e;
        }
    }

    @Test
    public void serverIgnoringRangeIsReported() {
        assertTrue(openFails(new FakeLane(Mode.NO_RANGE, 0), new FakeLane(Mode.NO_RANGE, 0)) instanceof Spread.NoRange);
    }

    @Test
    public void errorsFailSoCallerFallsBack() {
        openFails(new FakeLane(Mode.FORBIDDEN, 0), new FakeLane(Mode.FORBIDDEN, 0));
        openFails(new FakeLane(Mode.ERROR, 0), new FakeLane(Mode.ERROR, 0));
        openFails(new FakeLane(Mode.SHORT, 0), new FakeLane(Mode.SHORT, 0));
        openFails(new FakeLane(Mode.DEAD, 0), new FakeLane(Mode.DEAD, 0));          // giveUpMs
    }

    @Test
    public void changedFileSizeIsRefused() {
        // друга адреса бачить інший файл — склеювати не можна
        openFails(new FakeLane(Mode.OK, 3), new FakeLane(Mode.OTHER_SIZE, 0));
    }

    @Test
    public void closeCancelsAndUnblocks() throws Exception {
        FakeLane a = new FakeLane(Mode.STALL_MIDWAY, 0), b = new FakeLane(Mode.STALL_MIDWAY, 0);
        Spread s = spread(0, -1, new AtomicLong(), a, b);
        s.stallMs = 60_000;
        s.slowMs = 60_000;
        s.open();
        new Thread(() -> {
            try {
                Thread.sleep(200);
            } catch (InterruptedException ignored) {
            }
            s.close();
        }).start();
        long t = System.currentTimeMillis();
        try {
            drain(s);
            fail();
        } catch (IOException expected) {
            assertTrue(System.currentTimeMillis() - t < 1_500);
        }
        Thread.sleep(200);
        assertTrue(a.cancelled > 0 && b.cancelled > 0);
    }

    private static int usable(String... ips) throws IOException {
        List<InetAddress> all = new ArrayList<>();
        for (String ip : ips) all.add(InetAddress.getByName(ip));
        return Spread.usable(all.toArray(new InetAddress[0])).size();
    }

    @Test
    public void onlyDistinctPublicAddresses() throws IOException {
        assertEquals(3, usable("176.58.88.1", "176.58.88.2", "176.58.92.3"));
        assertEquals(0, usable("176.58.88.1"));
        assertEquals(0, usable("176.58.88.1", "176.58.88.1"));
        assertEquals(0, usable("100.101.102.103", "176.58.88.1", "176.58.88.2"));    // Tailscale на пристрої
        assertEquals(0, usable("192.168.1.198", "176.58.88.2"));
        assertEquals(0, usable("127.0.0.1", "127.0.0.2"));
        assertEquals(0, usable("fd7a:115c:a1e0::1", "176.58.88.1", "176.58.88.2"));
        assertEquals(2, usable("2a01:7e01::1", "2a01:7e01::2"));
        assertEquals(2, usable("100.128.0.1", "100.63.0.1"));                          // поза 100.64/10
    }

    @Test
    public void contentRange() {
        assertArrayEquals(new long[]{0, 9, 10}, Spread.contentRange("bytes 0-9/10"));
        for (String bad : new String[]{null, "bytes */10", "bytes 0-9/*", "0-9/10", "bytes 5-4/10", "bytes 0-10/10"}) {
            assertEquals(bad, null, Spread.contentRange(bad));
        }
    }
}
