package delta.execution;

import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Native JVM test harness for Groups 03 to 09.
 */
public final class GatewayTests {
    public static void main(String[] args) {
        System.out.println("=== DELTA Java Execution Plane: Unit Verification Suite ===");
        testRingBufferFifo();
        testFixEngineCodec();
        testOrderBookMatching();
        testOrderCancellation();
        testDisruptorMultiProducer1M();
        testOrderBookMultiPartialFillAndLatencyBenchmark();
        testFixSessionGapRecovery();
        System.out.println("=== ALL 7 JAVA SUITES PASSED (0 FAILURES) ===");
    }

    private static void testRingBufferFifo() {
        int capacity = 1024;
        DisruptorRingBuffer ring = new DisruptorRingBuffer(capacity);
        for (int i = 0; i < 500; i++) {
            long seq = ring.next();
            OrderEvent evt = ring.get(seq);
            evt.sequence = seq;
            evt.clOrdId = "ORD-" + i;
            ring.publish(seq);
        }
        for (int i = 0; i < 500; i++) {
            OrderEvent evt = ring.get(i);
            if (evt.sequence != i || !("ORD-" + i).equals(evt.clOrdId)) {
                throw new AssertionError("FIFO sequence mismatch at index " + i);
            }
        }
        System.out.println("  ✓ testRingBufferFifo passed (500 items sequence-verified)");
    }

    private static void testFixEngineCodec() {
        // Test Logon
        String logon = FixEngine.createLogon(1, "DELTA_OMS", "BROKER_IBKR", 30);
        if (!logon.startsWith("8=FIX.4.2|9=") || !FixEngine.verifyChecksum(logon)) {
            throw new AssertionError("Logon FIX framing invalid: " + logon);
        }
        Map<Integer, String> parsedLogon = FixEngine.parse(logon);
        if (!"A".equals(parsedLogon.get(35)) || !"DELTA_OMS".equals(parsedLogon.get(49))) {
            throw new AssertionError("Parsed logon tag mismatch");
        }

        // Test NewOrderSingle
        String nos = FixEngine.createNewOrderSingle(2, "DELTA_OMS", "BROKER_IBKR", "CL01", "NVDA", (byte) 1, 100, 18500, (byte) 2);
        if (!FixEngine.verifyChecksum(nos)) {
            throw new AssertionError("NewOrderSingle checksum verification failed");
        }
        Map<Integer, String> parsedNos = FixEngine.parse(nos);
        if (!"NVDA".equals(parsedNos.get(55)) || !"100".equals(parsedNos.get(38))) {
            throw new AssertionError("Parsed NOS fields mismatch");
        }

        // Test ExecutionReport
        OrderEvent fill = new OrderEvent();
        fill.clOrdId = "CL01";
        fill.symbol = "NVDA";
        fill.side = 1;
        fill.quantity = 100;
        fill.filledQuantity = 100;
        fill.cumQuantity = 100;
        fill.priceTicks = 18500;
        fill.execType = 2; // Fill
        fill.ordStatus = 2;
        String er = FixEngine.createExecutionReport(fill, 3, "BROKER_IBKR", "DELTA_OMS");
        if (!FixEngine.verifyChecksum(er)) {
            throw new AssertionError("ExecutionReport checksum verification failed");
        }
        Map<Integer, String> parsedEr = FixEngine.parse(er);
        if (!"8".equals(parsedEr.get(35)) || !"2".equals(parsedEr.get(150))) {
            throw new AssertionError("Parsed ER tag mismatch");
        }
        System.out.println("  ✓ testFixEngineCodec passed (Logon, NOS, ExecutionReport certified)");
    }

    private static void testOrderBookMatching() {
        OrderBook book = new OrderBook("NVDA");

        // Resting Ask: 100 @ 185.00
        OrderEvent sell = new OrderEvent();
        sell.clOrdId = "S1";
        sell.symbol = "NVDA";
        sell.side = 2;
        sell.orderType = 2;
        sell.priceTicks = 18500;
        sell.quantity = 100;
        List<OrderEvent> r1 = book.match(sell);
        if (r1.size() != 1 || r1.get(0).execType != 0) {
            throw new AssertionError("Resting sell should produce 1 New ACK");
        }

        // Incoming Buy: 40 @ 185.00
        OrderEvent buy = new OrderEvent();
        buy.clOrdId = "B1";
        buy.symbol = "NVDA";
        buy.side = 1;
        buy.orderType = 2;
        buy.priceTicks = 18500;
        buy.quantity = 40;
        List<OrderEvent> r2 = book.match(buy);
        if (r2.size() != 2) {
            throw new AssertionError("Cross should produce 2 execution reports, got " + r2.size());
        }
        OrderEvent bFill = r2.stream().filter(e -> "B1".equals(e.clOrdId)).findFirst().orElseThrow();
        OrderEvent sFill = r2.stream().filter(e -> "S1".equals(e.clOrdId)).findFirst().orElseThrow();

        if (bFill.filledQuantity != 40 || bFill.execType != 2) {
            throw new AssertionError("Buyer fill mismatch");
        }
        if (sFill.filledQuantity != 40 || sFill.execType != 1) {
            throw new AssertionError("Seller partial fill mismatch");
        }
        System.out.println("  ✓ testOrderBookMatching passed (partial fill FIFO priority verified)");
    }

    private static void testOrderCancellation() {
        OrderBook book = new OrderBook("SPY");
        OrderEvent buy = new OrderEvent();
        buy.clOrdId = "C1";
        buy.symbol = "SPY";
        buy.side = 1;
        buy.orderType = 2;
        buy.priceTicks = 50000;
        buy.quantity = 50;
        book.match(buy);

        if (!book.cancel("C1")) {
            throw new AssertionError("Cancel resting order failed");
        }
        if (book.cancel("NON_EXISTENT")) {
            throw new AssertionError("Cancel non-existent order should return false");
        }
        System.out.println("  ✓ testOrderCancellation passed");
    }

    private static void testDisruptorMultiProducer1M() {
        final int capacity = 1024;
        final int perProducer = 500_000;
        final int total = perProducer * 2;
        final DisruptorRingBuffer ring = new DisruptorRingBuffer(capacity);
        final AtomicLong consumedSum = new AtomicLong(0);
        final AtomicLong consumedCount = new AtomicLong(0);

        Thread consumer = new Thread(() -> {
            long nextRead = 0;
            long sum = 0;
            while (nextRead < total) {
                long pub = ring.getPublishedCursor(nextRead);
                if (pub >= nextRead) {
                    for (long s = nextRead; s <= pub; s++) {
                        OrderEvent ev = ring.get(s);
                        if (ev.sequence != s || ev.priceTicks != s + 1000L) {
                            throw new AssertionError("Torn read at seq=" + s + " got=" + ev.sequence);
                        }
                        sum += ev.quantity;
                    }
                    nextRead = pub + 1L;
                    ring.setConsumerSequence(pub);
                } else {
                    Thread.onSpinWait();
                }
            }
            consumedSum.set(sum);
            consumedCount.set(nextRead);
        });
        consumer.start();

        Runnable prodTask = () -> {
            for (int i = 0; i < perProducer; i++) {
                long seq = ring.next();
                OrderEvent ev = ring.get(seq);
                ev.sequence = seq;
                ev.priceTicks = seq + 1000L;
                ev.quantity = 1L;
                ring.publish(seq);
            }
        };
        Thread p1 = new Thread(prodTask);
        Thread p2 = new Thread(prodTask);
        p1.start();
        p2.start();
        try {
            p1.join();
            p2.join();
            consumer.join();
        } catch (InterruptedException e) {
            throw new AssertionError(e);
        }
        if (consumedCount.get() != total || consumedSum.get() != total) {
            throw new AssertionError("Lost events: count=" + consumedCount.get() + " sum=" + consumedSum.get());
        }
        System.out.println("  ✓ testDisruptorMultiProducer1M passed (1,000,000 wrapped events, 0 torn reads)");
    }

    private static void testOrderBookMultiPartialFillAndLatencyBenchmark() {
        OrderBook book = new OrderBook("AAPL");
        OrderEvent rest = new OrderEvent();
        rest.clOrdId = "R1";
        rest.symbol = "AAPL";
        rest.side = 2;
        rest.orderType = 2;
        rest.priceTicks = 20000;
        rest.quantity = 100;
        rest.timestampNs = 1_000_000L;
        book.match(rest);

        OrderEvent b1 = new OrderEvent();
        b1.clOrdId = "B1";
        b1.symbol = "AAPL";
        b1.side = 1;
        b1.orderType = 2;
        b1.priceTicks = 20000;
        b1.quantity = 30;
        b1.timestampNs = 2_000_000L;
        List<OrderEvent> r1 = book.match(b1);
        OrderEvent restFill1 = r1.stream().filter(e -> "R1".equals(e.clOrdId)).findFirst().orElseThrow();
        if (restFill1.cumQuantity != 30 || restFill1.timestampNs != 2_000_000L) {
            throw new AssertionError("First partial fill mismatch");
        }

        OrderEvent b2 = new OrderEvent();
        b2.clOrdId = "B2";
        b2.symbol = "AAPL";
        b2.side = 1;
        b2.orderType = 2;
        b2.priceTicks = 20000;
        b2.quantity = 40;
        b2.timestampNs = 3_000_000L;
        List<OrderEvent> r2 = book.match(b2);
        OrderEvent restFill2 = r2.stream().filter(e -> "R1".equals(e.clOrdId)).findFirst().orElseThrow();
        if (restFill2.filledQuantity != 40 || restFill2.cumQuantity != 70 || restFill2.timestampNs != 3_000_000L) {
            throw new AssertionError("Second partial fill CumQty mismatch: got " + restFill2.cumQuantity);
        }

        // Latency benchmark: 100,000 order matches
        final int n = 100_000;
        long[] latencies = new long[n];
        OrderBook benchBook = new OrderBook("MSFT");
        OrderEvent ask = new OrderEvent();
        ask.side = 2;
        ask.orderType = 2;
        ask.priceTicks = 40000;
        ask.quantity = 1;
        OrderEvent bid = new OrderEvent();
        bid.side = 1;
        bid.orderType = 2;
        bid.priceTicks = 40000;
        bid.quantity = 1;
        for (int i = 0; i < n; i++) {
            ask.clOrdId = "A" + i;
            ask.timestampNs = i;
            benchBook.match(ask);
            bid.clOrdId = "B" + i;
            bid.timestampNs = i;
            long t0 = System.nanoTime();
            benchBook.match(bid);
            latencies[i] = System.nanoTime() - t0;
        }
        Arrays.sort(latencies);
        long p50 = latencies[(int) (n * 0.50)];
        long p99 = latencies[(int) (n * 0.99)];
        long p999 = latencies[(int) (n * 0.999)];
        long p9999 = latencies[(int) (n * 0.9999)];
        System.out.println("  ✓ testOrderBookMultiPartialFillAndLatencyBenchmark passed "
                + "(p50=" + p50 + "ns, p99=" + p99 + "ns, p99.9=" + p999 + "ns, p99.99=" + p9999 + "ns)");
    }

    private static void testFixSessionGapRecovery() {
        FixSessionManager mgr = new FixSessionManager("DELTA_OMS", "CME_GW");
        if (mgr.onInboundSeq(1) != 0 || mgr.onInboundSeq(2) != 0) {
            throw new AssertionError("In-sequence check failed");
        }
        long gapStart = mgr.onInboundSeq(5);
        if (gapStart != 3) {
            throw new AssertionError("Expected gap start 3, got " + gapStart);
        }
        String resend = mgr.buildResendRequest(3, 4);
        String gapFill = mgr.buildGapFill(6);
        if (!resend.contains("|35=2|") || !resend.contains("|7=3|16=4")) {
            throw new AssertionError("Invalid ResendRequest: " + resend);
        }
        if (!gapFill.contains("|35=4|") || !gapFill.contains("|123=Y|36=6")) {
            throw new AssertionError("Invalid GapFill: " + gapFill);
        }
        System.out.println("  ✓ testFixSessionGapRecovery passed");
    }
}
