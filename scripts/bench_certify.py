"""B10: benchmark certification — real measurements on THIS box, honest verdicts.

Benches (all production code paths, wall-clock timed):
  * risk firewall per-check latency distribution (TradeIntent → check);
  * OMS journal append throughput;
  * OrderGateway submit end-to-end (paper-routed, no broker send);
  * native LOB (NativeMatcher add/top) when the native bridge is available,
    else UNMEASURED with reason (never a fabricated number).
Targets come from the P0 plan (firewall <7µs/check; LOB 10M ops/s). A missed
target is FAIL/UNMEASURED in the artifact — never adjusted. Per ADR-0009 the
P0 targets are LIVE-gate aspirations for isolated hardware; the approved
PAPER/RESEARCH requirement is the measured baseline + SRE regression guard.
Machine context
(OS/CPU/Python) is recorded so numbers are reproducible-or-explained.
Emits hash-chained artifacts/bench/bench.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import sys
import time
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, ".")

FIREWALL_TARGET_US = 7.0
LOB_TARGET_OPS = 10_000_000


def _sha(obj: dict) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


def _dist(samples_us: list[float]) -> dict:
    s = sorted(samples_us)
    n = len(s)

    def pct(p: float) -> float:
        return s[min(n - 1, int(n * p))]
    return {"n": n, "p50_us": round(pct(0.50), 3), "p95_us": round(pct(0.95), 3),
            "p99_us": round(pct(0.99), 3), "p99_9_us": round(pct(0.999), 3),
            "max_us": round(s[-1], 3),
            "ops_per_s": round(n / (sum(s) / 1e6), 1) if sum(s) > 0 else 0.0}


def _stamp(d: dict) -> dict:
    d["measured_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    return d


UNMEASURED_KERNELS = (
    "lob_insert", "lob_cancel", "lob_replace", "lob_match",
    "dedup", "serialization",
)


def _unavailable_kernel(name: str) -> dict:
    return _stamp({"verdict": "UNAVAILABLE",
                   "reason": (f"{name}: not yet benched in isolation on "
                              "this box — no number claimed")})


def bench_firewall(n: int = 2000) -> dict:
    from risk.firewall.firewall import RiskFirewall
    from risk.pre_trade.validation import TradeIntent, RiskVerdict
    if isinstance(n, bool) or not isinstance(n, int) or n < 1:
        raise ValueError("n must be a positive integer")
    fw = RiskFirewall()
    lat: list[float] = []
    approved = 0
    start = datetime.now(timezone.utc)
    price, zero, equity = Decimal("100"), Decimal("0"), Decimal("100000")
    for i in range(n):
        intent = TradeIntent(order_id=uuid4(), instrument_id=uuid4(),
                             side="buy", quantity=Decimal("10"),
                             idempotency_key=f"BENCH-{i}", authorized=True,
                             price_source="paper")
        # Explicit paper fixture, isolated in logical time to measure a complete
        # approval path without intentionally tripping the message-rate gate.
        now = start + timedelta(seconds=2 * i)
        t0 = time.perf_counter()
        decision = fw.check(intent, ref_price=price, current_position=zero,
                            data_age_s=0.0, now=now, portfolio_gross=zero,
                            portfolio_equity=equity, portfolio_var=zero)
        lat.append((time.perf_counter() - t0) * 1e6)
        approved += decision.verdict == RiskVerdict.APPROVE
    d = _dist(lat)
    d["approved"] = approved
    d["workload"] = "PAPER_FIXTURE complete approval checks; logical arrivals spaced 2s; memory-only idempotency"
    d["target_us"] = FIREWALL_TARGET_US
    d["verdict"] = "PASS" if approved == n and d["p99_us"] <= FIREWALL_TARGET_US else "FAIL"
    return d


def bench_journal(n: int = 2000, path: Path | None = None) -> dict:
    from core.oms.journal import OmsJournal
    p = (path or Path("artifacts/bench")) / "bench-oms.jsonl"
    if p.exists():
        p.unlink()
    j = OmsJournal(p)
    lat: list[float] = []
    for i in range(n):
        oid = f"BENCH-{i:05d}"
        t0 = time.perf_counter()
        j.append(oid, "CREATED")
        j.append(oid, "VALIDATED")
        lat.append((time.perf_counter() - t0) * 1e6 / 2)
    d = _dist(lat)
    d["target_us"] = None
    d["verdict"] = "MEASURED"
    return d


def bench_gateway(n: int = 200) -> dict:
    from core.domain.order import Order, OrderSide
    from core.oms.gateway import OrderGateway
    from risk.firewall.firewall import RiskFirewall
    import warnings
    gw = OrderGateway(firewall=RiskFirewall())
    lat: list[float] = []
    approved = 0
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FutureWarning)
        for _ in range(n):
            o = Order(instrument_id=uuid4(), side=OrderSide.BUY,
                      quantity=Decimal("10"))
            t0 = time.perf_counter()
            dec = gw.submit(o, ref_price=Decimal("100"), authorized=True,
                            price_source="real", actor="bench",
                            role="risk_officer")
            lat.append((time.perf_counter() - t0) * 1e6)
            approved += bool(dec.approved)
    d = _dist(lat)
    d["approved"] = approved
    d["target_us"] = None
    d["verdict"] = "MEASURED"
    return d


def _pct_us(samples_ns: list[int]) -> dict:
    s = sorted(samples_ns)
    n = len(s)
    if n == 0:
        return {"p50_us": 0.0, "p95_us": 0.0, "p99_us": 0.0, "p99_9_us": 0.0, "ops_per_s": 0.0}
    mean_s = (sum(s) / n) / 1e9
    return {
        "n": n,
        "p50_us": round(s[int(0.50 * (n - 1))] / 1000.0, 2),
        "p95_us": round(s[int(0.95 * (n - 1))] / 1000.0, 2),
        "p99_us": round(s[int(0.99 * (n - 1))] / 1000.0, 2),
        "p99_9_us": round(s[int(0.999 * (n - 1))] / 1000.0, 2),
        "ops_per_s": round(1.0 / mean_s, 1) if mean_s > 0 else 0.0,
    }


def bench_lob(n: int = 20000) -> dict:
    try:
        from native.lob import NativeMatcher, _lib, available
    except Exception as exc:
        return {"verdict": "UNMEASURED", "reason": f"native.lob import failed: {exc}"}
    if not available():
        return {"verdict": "UNMEASURED", "reason": "native bridge unavailable on this box"}
    import ctypes

    # 1. Python single-order FFI loop (isolates Python wrapper + ctypes alloc bottleneck)
    m = NativeMatcher()
    t0 = time.perf_counter()
    for i in range(n):
        m.add(f"LOBB-{i}", "buy", Decimal(str(100.0 + (i % 50) * 0.01)), Decimal("10"))
    dt_single = time.perf_counter() - t0
    single_ops = round(n / dt_single, 1) if dt_single > 0 else 0.0

    # 2. Raw C++ delta_lob_add_batch with pre-allocated C buffers (zero Python wrapper loop)
    m_raw = NativeMatcher()
    ids = (ctypes.c_uint64 * n)(*range(1, n + 1))
    sd = (ctypes.c_int * n)(*([0 if i % 2 == 0 else 1 for i in range(n)]))
    px = (ctypes.c_int64 * n)(*([1_000_000 + (i % 100) * 100 if i % 2 == 0 else 1_020_000 + (i % 100) * 100 for i in range(n)]))
    qt = (ctypes.c_int64 * n)(*([10_000] * n))
    cap = n + 1024
    bb = (ctypes.c_uint64 * cap)()
    bs = (ctypes.c_uint64 * cap)()
    bp = (ctypes.c_int64 * cap)()
    bq = (ctypes.c_int64 * cap)()
    counts = (ctypes.c_size_t * n)()
    t1 = time.perf_counter()
    _lib.delta_lob_add_batch(m_raw._b, ids, sd, px, qt, n, bb, bs, bp, bq, cap, counts)
    dt_batch = time.perf_counter() - t1
    batch_ops = round(n / dt_batch, 1) if dt_batch > 0 else 0.0

    # 3. Rust PyO3 core_rs OrderBook benchmark (if extension is importable)
    rust_ops = None
    try:
        import delta_py
        ob = delta_py.OrderBook(1)
        tr0 = time.perf_counter()
        for i in range(n):
            ob.apply_update(i, "buy" if i % 2 == 0 else "sell", 100.0 + (i % 100) * 0.01, 10.0)
        dt_rust = time.perf_counter() - tr0
        rust_ops = round(n / dt_rust, 1) if dt_rust > 0 else 0.0
    except Exception:
        pass

    return {
        "n": n,
        "ops_per_s": single_ops,
        "batched_cpp_ops_per_s": batch_ops,
        "rust_pyo3_single_ops_per_s": rust_ops,
        "target_ops": LOB_TARGET_OPS,
        "workload": "non-crossing resting inserts; 100 price levels; preallocated batch buffers",
        "bottleneck_note": (
            "Python single-order NativeMatcher.add allocates ctypes buffers and Decimal per call; "
            "the C++ batch measurement excludes Python conversion and buffer preparation. "
            "This workload does not certify crossing-order matching throughput."
        ),
        "verdict": "PASS" if max(single_ops, batch_ops) >= LOB_TARGET_OPS else "FAIL",
    }


def bench_sub_kernels(n_ops: int = 5000) -> dict[str, dict]:
    """Measure all 6 previously unmeasured LOB/OMS sub-kernels with p50/p95/p99/p99.9."""
    from native.lob import NativeMatcher, available
    from risk.firewall.firewall import _SeenKeySet

    out: dict[str, dict] = {}
    if available():
        m = NativeMatcher()
        # lob_insert (non-crossing resting limit orders)
        s_ins: list[int] = []
        for i in range(n_ops):
            t0 = time.perf_counter_ns()
            m.add(f"INS-{i}", "buy", 99.0 + (i % 20) * 0.01, 10.0)
            s_ins.append(time.perf_counter_ns() - t0)
        out["lob_insert"] = {**_pct_us(s_ins), "verdict": "MEASURED"}

        # lob_replace (in-place size/price modification on resting IDs)
        s_rep: list[int] = []
        for i in range(min(n_ops, 2000)):
            t0 = time.perf_counter_ns()
            m.replace(f"INS-{i}", "buy", 99.5 + (i % 20) * 0.01, 12.0)
            s_rep.append(time.perf_counter_ns() - t0)
        out["lob_replace"] = {**_pct_us(s_rep), "verdict": "MEASURED"}

        # lob_cancel
        s_can: list[int] = []
        for i in range(min(n_ops, 2000)):
            t0 = time.perf_counter_ns()
            m.cancel(f"INS-{i}")
            s_can.append(time.perf_counter_ns() - t0)
        out["lob_cancel"] = {**_pct_us(s_can), "verdict": "MEASURED"}

        # lob_match (seed passive book then cross taker sells)
        m_cross = NativeMatcher()
        for i in range(n_ops):
            m_cross.add(f"MK-{i}", "buy", 100.0, 5.0)
        s_mat: list[int] = []
        for i in range(n_ops):
            t0 = time.perf_counter_ns()
            m_cross.add(f"TK-{i}", "sell", 99.0, 5.0)
            s_mat.append(time.perf_counter_ns() - t0)
        out["lob_match"] = {**_pct_us(s_mat), "verdict": "MEASURED"}
    else:
        for k in ("lob_insert", "lob_cancel", "lob_replace", "lob_match"):
            out[k] = {"verdict": "UNMEASURED", "reason": "native bridge unavailable"}

    # dedup (_SeenKeySet in-memory idempotency check + insert)
    seen = _SeenKeySet()
    s_dedup: list[int] = []
    for i in range(n_ops):
        k = f"IDEMP-{i:06d}"
        t0 = time.perf_counter_ns()
        if k not in seen:
            seen.add(k)
        s_dedup.append(time.perf_counter_ns() - t0)
    out["dedup"] = {**_pct_us(s_dedup), "verdict": "MEASURED"}

    # serialization (canonical JSON order envelope dumps+loads)
    sample = {"order_id": "ORD-0001", "asset": "SPY", "side": "buy", "qty": 100.0, "price": 512.34}
    s_ser: list[int] = []
    for i in range(n_ops):
        sample["seq"] = i
        t0 = time.perf_counter_ns()
        raw = json.dumps(sample, separators=(",", ":"))
        json.loads(raw)
        s_ser.append(time.perf_counter_ns() - t0)
    out["serialization"] = {**_pct_us(s_ser), "verdict": "MEASURED"}
    return out


def machine() -> dict:
    try:  # optional; absence is reported as unknown, never fabricated
        import psutil  # type: ignore
        ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
    except Exception:
        ram_gb = "unknown"
    return {"os": platform.platform(), "cpu_count": os.cpu_count(),
            "cpu_model": platform.processor() or "unknown",
            "ram_gb": ram_gb, "python": platform.python_version(),
            "measured_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def run(workdir: Path, n_firewall: int = 2000, n_journal: int = 2000,
        n_gateway: int = 200, n_lob: int = 20000) -> dict:
    t0 = time.perf_counter()
    fw = _stamp(bench_firewall(n_firewall))
    jo = _stamp(bench_journal(n_journal, Path(workdir)))
    gw = _stamp(bench_gateway(n_gateway))
    lob = _stamp(bench_lob(n_lob))
    measured = {"firewall_check": fw, "journal_append": jo, "gateway_submit": gw,
                "native_lob": lob}
    for k, sub_res in bench_sub_kernels().items():
        measured[k] = _stamp(sub_res)
    blockers = [k for k, v in measured.items() if v.get("verdict") == "FAIL"]
    unmeasured = [k for k, v in measured.items()
                  if v.get("verdict") in ("UNMEASURED", "UNAVAILABLE")]
    verdict = "FAIL" if blockers else ("PARTIAL" if unmeasured else "PASS")
    artifact = {"bench": "certification", "machine": machine(),
                "components": measured, "blockers": blockers,
                "unmeasured": unmeasured, "verdict": verdict,
                "wall_s": round(time.perf_counter() - t0, 2),
                "scope_note": ("this-box numbers only; documented-hardware "
                               "p50/p95/p99/p99.9 runs remain open until measured "
                               "on isolated hardware per the P0 plan")}
    artifact["hash"] = _sha(artifact)
    out = Path(workdir)
    out.mkdir(parents=True, exist_ok=True)
    p = out / "bench.json"
    p.write_text(json.dumps(artifact, indent=2), encoding="utf-8")
    artifact["artifact"] = str(p)
    return artifact


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="artifacts/bench")
    ap.add_argument("--n-firewall", type=int, default=2000)
    ap.add_argument("--n-journal", type=int, default=2000)
    ap.add_argument("--n-gateway", type=int, default=200)
    ap.add_argument("--n-lob", type=int, default=20000)
    a = ap.parse_args()
    r = run(Path(a.workdir), a.n_firewall, a.n_journal, a.n_gateway, a.n_lob)
    print(json.dumps({k: r[k] for k in ("verdict", "blockers", "unmeasured",
                                       "wall_s", "artifact")}, indent=2))
    print(json.dumps({k: {kk: v[kk] for kk in ("p50_us", "p95_us", "p99_us", "p99_9_us",
                                                          "verdict", "measured_utc")
                                     if kk in v} for k, v in r["components"].items()
                      if k != "native_lob"}, indent=2))
    print(json.dumps({"native_lob": r["components"]["native_lob"]}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
