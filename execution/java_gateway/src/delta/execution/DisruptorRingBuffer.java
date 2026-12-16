package delta.execution;

import java.lang.invoke.MethodHandles;
import java.lang.invoke.VarHandle;
import java.util.concurrent.atomic.AtomicLongArray;

/**
 * Lock-free, mechanical sympathy LMAX-style ring buffer.
 * Separates slot claiming from slot publication via per-slot sequence barriers
 * and consumer gating sequences to prevent torn reads and wrap-around overwrites.
 */
public final class DisruptorRingBuffer {
    private final int bufferSize;
    private final int mask;
    private final OrderEvent[] entries;
    private final AtomicLongArray availableSeq;

    // Cache-line padding around nextSequence and gatingSequence
    protected long p1, p2, p3, p4, p5, p6, p7;
    private volatile long nextSequence = -1L;
    protected long p8, p9, p10, p11, p12, p13, p14;
    private volatile long gatingSequence = -1L;
    protected long p15, p16, p17, p18, p19, p20, p21;

    private static final VarHandle NEXT_SEQ;
    private static final VarHandle GATING_SEQ;

    static {
        try {
            MethodHandles.Lookup l = MethodHandles.lookup();
            NEXT_SEQ = l.findVarHandle(DisruptorRingBuffer.class, "nextSequence", long.class);
            GATING_SEQ = l.findVarHandle(DisruptorRingBuffer.class, "gatingSequence", long.class);
        } catch (ReflectiveOperationException e) {
            throw new ExceptionInInitializerError(e);
        }
    }

    public DisruptorRingBuffer(int capacity) {
        if (Integer.bitCount(capacity) != 1) {
            throw new IllegalArgumentException("Capacity must be a power of 2");
        }
        this.bufferSize = capacity;
        this.mask = capacity - 1;
        this.entries = new OrderEvent[capacity];
        this.availableSeq = new AtomicLongArray(capacity);
        for (int i = 0; i < capacity; i++) {
            this.entries[i] = new OrderEvent();
            this.availableSeq.set(i, -1L);
        }
    }

    /**
     * Claim the next slot sequence, applying spin-backpressure against consumer gating.
     */
    public long next() {
        long seq = (long) NEXT_SEQ.getAndAdd(this, 1L) + 1L;
        long wrapPoint = seq - bufferSize;
        while (wrapPoint > (long) GATING_SEQ.getVolatile(this)) {
            Thread.onSpinWait();
        }
        return seq;
    }

    /**
     * Non-blocking claim attempt; returns -1L if ring buffer is full relative to gatingSequence.
     */
    public long tryNext() {
        while (true) {
            long current = (long) NEXT_SEQ.getVolatile(this);
            long next = current + 1L;
            if (next - bufferSize > (long) GATING_SEQ.getVolatile(this)) {
                return -1L;
            }
            if (NEXT_SEQ.compareAndSet(this, current, next)) {
                return next;
            }
        }
    }

    public OrderEvent get(long sequence) {
        return entries[(int) (sequence & mask)];
    }

    public void publish(long sequence) {
        availableSeq.setRelease((int) (sequence & mask), sequence);
    }

    public boolean isPublished(long sequence) {
        return availableSeq.getAcquire((int) (sequence & mask)) == sequence;
    }

    public void setConsumerSequence(long sequence) {
        GATING_SEQ.setRelease(this, sequence);
    }

    public int getBufferSize() {
        return bufferSize;
    }

    public long getCursor() {
        return (long) NEXT_SEQ.getVolatile(this);
    }

    /**
     * Highest contiguous sequence published in availableSeq starting from expectedSeq.
     */
    public long getPublishedCursor(long fromSeq) {
        long cursor = fromSeq - 1L;
        long next = fromSeq;
        while (availableSeq.getAcquire((int) (next & mask)) == next) {
            cursor = next;
            next++;
        }
        return cursor;
    }
}
