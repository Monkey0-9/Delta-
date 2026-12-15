# DELTA High-Performance Architecture

## Overview

DELTA is a **multi-language high-performance quantitative trading platform** designed for institutional-grade determinism, low latency, and fail-closed safety. Performance-critical order book, simulation, numerical, and execution paths are implemented in **Rust** and **Java**, while **Python** orchestrates research, AI/NCM reasoning, risk governance, and CLI/REPL workflows.

---

## Language & Crate Architecture

### 1. Rust Core Engine (`core_rs/` — PyO3 `delta_py`)
Modular Rust workspace crates (`Cargo.toml`) compiled into the `delta_py` Python extension module via PyO3 0.29:
- **`core_rs/delta_types`**: Fixed-point `Price`, `Qty`, `Money`, `TimestampNs`, `Side`, `Order`, `Fill`, `RiskLimits`, and `DeltaError` contracts (eliminating floating-point drift).
- **`core_rs/delta_book`**: Deterministic L1/L2 `OrderBook` with $O(1)$ cached top-of-book, $O(\log N)$ level updates, monotonic timestamp validation, and streaming bar aggregators (Time, Volume, Dollar, Imbalance).
- **`core_rs/delta_features`**: Native technical and quantitative feature kernels.
- **`core_rs/delta_engine`**: Deterministic event loop, fill/slippage simulator, portfolio ledger, and fail-closed `RiskGate` (kill switch, notional/leverage/drawdown checks).
- **`core_rs/delta_py`**: PyO3 `cdylib`/`rlib` bindings exposing `core_rs` types, order book, features, and simulation engine to `python/delta/`.

### 2. Rust Native C-ABI Kernels (`rust/` — `delta_native`)
Standalone C-ABI `cdylib` (`delta_native.dll` / `libdelta_native.so`) loaded dynamically via `ctypes` in `native/accel.py` with automatic NumPy fallbacks:
- **Technical & Statistical Kernels**: Wilder RSI, Rolling Mean/Std, Spearman Rank IC, Equal Risk Contribution (ERC) covariance sweeps.
- **NCM SIMD Kernels (`rust/src/fast.rs`)**: `delta_ncm_similarity` (AVX/NEON cosine alignment) and `delta_ncm_entropy` (zero-allocation Shannon entropy).

### 3. Java Execution Plane (`execution/java_gateway/`)
Pure-JDK 25 lock-free execution gateway (PAPER/SIM rails):
- **Disruptor SPSC Ring Buffer**: Cache-line-padded ring buffer for low-jitter order handoff.
- **Integer-Tick FIFO Matching**: Price-time priority matching engine.
- **FIX 4.2 / 4.4 Stream Codec**: Zero-copy parser/serializer with strict tag-10 checksum validation.

### 4. Python Orchestration (`python/delta/`, `core/`, `delta_os/`, `research/`)
- **Layered Quant Package (`python/delta/`)**: `analytics`, `cli`, `config`, `data`, `execution` (`replay.py`), `harness` (`algo.py`, `orchestrator.py`, `parallel.py`, `research.py`), and `strategy`.
- **Canonical 12-Stage Pipeline (`core/canonical_pipeline.py`)**: End-to-end PIT ingestion, feature extraction, alpha neutralization, regime classification, portfolio allocation, risk firewall, OMS, reconciliation, and SHA-256 audit logging.

---

## Architecture Diagram

```text
┌────────────────────────────────────────────────────────────────────────┐
│                     Python Orchestration Layer                         │
│   python/delta/ · core/ · delta_os/ · research/ · apps/cli/            │
└───────────────┬────────────────────────────────────────┬───────────────┘
                │ PyO3 (delta_py) & C-ABI (delta_native) │ TCP Loopback
┌───────────────▼───────────────────────┐  ┌─────────────▼───────────────┐
│        Rust Workspace (Cargo)         │  │    Java Execution Plane     │
├───────────────────────────────────────┤  ├─────────────────────────────┤
│ core_rs/delta_types, delta_book       │  │ Disruptor SPSC Ring Buffer  │
│ core_rs/delta_features, delta_engine  │  │ Integer-Tick FIFO Matching  │
│ rust/ (delta_native SIMD & stats)     │  │ FIX 4.2 / 4.4 Stream Codec  │
│ tui/  (Ratatui 11-view terminal)      │  │ (PAPER / SIM rails only)    │
└───────────────────────────────────────┘  └─────────────────────────────┘
```

---

## Building Native Components

### Prerequisites
- **Rust**: `1.80+` with `cargo` (`core_rs/`, `rust/`, `tui/`)
- **Python**: `3.11+` (`pip install -r requirements.txt` and `pip install -e ".[dev]"`)
- **Java** *(optional, for Java execution plane)*: JDK `25+` (`javac`, `java`)

### Build & Verify Commands

```bash
# Build all Rust workspace crates in release mode (opt-level 3, fat LTO)
cargo build --workspace --release

# Run all Rust unit and TUI integration tests
cargo test --workspace

# Run Rust/Python parity, throughput benchmark, and adversarial red-team suites
python -m pytest tests/parity/ tests/perf/ tests/red_team/ tests/unit_py/ -v
```

### Compile & Start the Java Execution Plane *(Optional)*
```powershell
# Windows (PowerShell)
$src = (Get-ChildItem -Recurse -Filter *.java -Path "execution/java_gateway/src").FullName
javac -d "execution/java_gateway/bin" $src
java -Xmx256m -cp execution/java_gateway/bin delta.execution.DeltaJavaGatewayServer 9876
```

```bash
# Linux / macOS
mkdir -p execution/java_gateway/bin
javac -d execution/java_gateway/bin $(find execution/java_gateway/src -name "*.java")
java -Xmx256m -cp execution/java_gateway/bin delta.execution.DeltaJavaGatewayServer 9876
```

---

## Measured Benchmarks & Verification

For empirical hardware measurements (Java Disruptor ring buffer, Rust `delta_native` vs NumPy/Pandas speedups, 12-stage pipeline latency, and TCP loopback IPC tax), see [BENCHMARKS.md](BENCHMARKS.md) and [docs/PERF_RUNTIME_VERDICT.md](docs/PERF_RUNTIME_VERDICT.md).

Run the throughput and parity test suites directly:
```bash
python -m pytest tests/perf/test_throughput_bench.py -v
python -m pytest tests/parity/test_rust_python_parity.py -v
```
