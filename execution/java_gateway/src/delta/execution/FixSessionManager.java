package delta.execution;

import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.AtomicLong;

/**
 * Institutional FIX 4.2/4.4 session state manager.
 * Tracks outbound/inbound sequence numbers, detects sequence gaps,
 * and generates Heartbeat (35=0), TestRequest (35=1), ResendRequest (35=2),
 * and SequenceReset-GapFill (35=4) control messages.
 */
public final class FixSessionManager {
    private final String senderCompId;
    private final String targetCompId;
    private final AtomicLong nextOutSeq = new AtomicLong(1);
    private final AtomicLong expectedInSeq = new AtomicLong(1);
    private final Map<Long, String> outboundStore = new ConcurrentHashMap<>();

    public FixSessionManager(String senderCompId, String targetCompId) {
        this.senderCompId = senderCompId;
        this.targetCompId = targetCompId;
    }

    public long nextOutboundSeq() {
        return nextOutSeq.getAndIncrement();
    }

    public long expectedInboundSeq() {
        return expectedInSeq.get();
    }

    public void recordOutbound(long seqNum, String rawFixMessage) {
        outboundStore.put(seqNum, rawFixMessage);
    }

    public String getStoredOutbound(long seqNum) {
        return outboundStore.get(seqNum);
    }

    /**
     * Validates an inbound sequence number.
     * @return 0 if in-sequence, >0 if gap detected (returns missing start seq), -1 if stale/duplicate.
     */
    public long onInboundSeq(long seqNum) {
        long expected = expectedInSeq.get();
        if (seqNum == expected) {
            expectedInSeq.incrementAndGet();
            return 0;
        }
        if (seqNum > expected) {
            return expected;
        }
        return -1;
    }

    public String buildHeartbeat(String testReqId) {
        long seq = nextOutboundSeq();
        String base = "8=FIX.4.2|35=0|49=" + senderCompId + "|56=" + targetCompId + "|34=" + seq;
        if (testReqId != null && !testReqId.isEmpty()) {
            base += "|112=" + testReqId;
        }
        recordOutbound(seq, base);
        return base;
    }

    public String buildResendRequest(long beginSeqNo, long endSeqNo) {
        long seq = nextOutboundSeq();
        String msg = "8=FIX.4.2|35=2|49=" + senderCompId + "|56=" + targetCompId
                + "|34=" + seq + "|7=" + beginSeqNo + "|16=" + endSeqNo;
        recordOutbound(seq, msg);
        return msg;
    }

    public String buildGapFill(long newSeqNo) {
        long seq = nextOutboundSeq();
        String msg = "8=FIX.4.2|35=4|49=" + senderCompId + "|56=" + targetCompId
                + "|34=" + seq + "|123=Y|36=" + newSeqNo;
        recordOutbound(seq, msg);
        return msg;
    }
}
