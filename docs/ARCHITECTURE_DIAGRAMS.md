# DELTA OS — Institutional Architecture & UML Diagrams

> **Authoritative Visual Reference** for DELTA OS (`v2.17.0`).  
> Every module, class, state, RPC method, and table schema in these diagrams is grounded directly in the repository source code (`core/`, `core_rs/`, `delta_os/`, `tui/`, `execution/`, `research/`, `governance/`, `learning/`).

---

## Table of Contents

1. [System Architecture Diagram (Multi-Plane Polyglot Runtime)](#1-system-architecture-diagram-multi-plane-polyglot-runtime)
2. [Bounded Contexts & Dependency Architecture](#2-bounded-contexts--dependency-architecture)
3. [UML Class Diagram — Core Domain, Canonical Pipeline & OMS](#3-uml-class-diagram--core-domain-canonical-pipeline--oms)
4. [UML Class Diagram — Native Rust (`core_rs`) Fixed-Point & Execution Engine](#4-uml-class-diagram--native-rust-core_rs-fixed-point--execution-engine)
5. [UML Sequence Diagram — Fail-Closed Order Lifecycle & Three-Way Reconciliation](#5-uml-sequence-diagram--fail-closed-order-lifecycle--three-way-reconciliation)
6. [UML Sequence Diagram — TUI / CLI JSON-RPC 2.0 Priority Kill-Switch & Dispatch](#6-uml-sequence-diagram--tui--cli-json-rpc-20-priority-kill-switch--dispatch)
7. [UML State Machine Diagram — Order Lifecycle & System Safety Modes](#7-uml-state-machine-diagram--order-lifecycle--system-safety-modes)
8. [UML Activity Diagram — 12-Stage Canonical Loop & Point-in-Time (PIT) Boundary](#8-uml-activity-diagram--12-stage-canonical-loop--point-in-time-pit-boundary)
9. [Entity-Relationship (ER) Diagram — Durable OMS & Hash-Chained Outcome Ledgers](#9-entity-relationship-er-diagram--durable-oms--hash-chained-outcome-ledgers)
10. [UML Deployment & Process Topology Diagram](#10-uml-deployment--process-topology-diagram)

---

## 1. System Architecture Diagram (Multi-Plane Polyglot Runtime)

```mermaid
flowchart TB
    subgraph Presentation["Presentation Plane (Terminal-Only — ADR-0006)"]
        TUI["Rust Ratatui 11-Screen TUI<br/>(tui/src/app.rs)"]
        CLI["OpenCode-Unified CLI<br/>(apps/cli/main.py — 42 commands)"]
        REPL["Interactive Python REPL<br/>(delta_os/repl.py)"]
    end

    subgraph IPC["IPC & Protocol Plane"]
        BRIDGE["JSON-RPC 2.0 Loopback Bridge<br/>(delta_os/bridge.py — Priority Lane)"]
        MCP["MCP Stdio Server<br/>(delta mcp)"]
    end

    subgraph CoreOMS["Core Quantitative & OMS Plane"]
        PIPE["CanonicalInstitutionalPipeline<br/>(core/canonical_pipeline.py — 12 Stages)"]
        OMS["OrderGateway<br/>(core/oms/gateway.py)"]
        SAFETY["SafetyState & AntiTiltGovernor<br/>(delta_os/safety.py)"]
        KILL["KillSwitch<br/>(governance/kill_switch.py)"]
    end

    subgraph ResearchML["Research, Alpha & ML Plane"]
        WF["Walk-Forward Engine<br/>(research/real_loop/walkforward.py)"]
        STYLE["Trading Style Trainer<br/>(research/style_training.py)"]
        PRISK["Portfolio Simplex Projection<br/>(research/real_loop/portfolio_risk.py)"]
        NCM["Next-Concept Modeling (NCM)<br/>19-Regime Discrete Ontology"]
        FM["Financial Neural Models<br/>(finance_model/)"]
    end

    subgraph DataPIT["Data & Temporal Integrity Plane"]
        SM["Security Master & Global Resolver<br/>(data/security_master/)"]
        PIT["Point-in-Time (PIT) Validator<br/>(data/tick_pit/)"]
        CAL["Exchange Calendars<br/>(data/market/)"]
        OSINT["OSINT & SEC EDGAR Engine<br/>(10-K/10-Q/8-K, Form 4, FRED)"]
    end

    subgraph NativeExec["Native Acceleration & Execution Plane"]
        CORERS["core_rs Workspace + PyO3 (delta_py)<br/>delta_types · delta_book · delta_features · delta_engine"]
        SIMD["delta_native C-ABI SIMD<br/>(rust/src/fast.rs — AVX/NEON)"]
        CPPLOB["C++20 Integer-Tick LOB<br/>(native/cpp/lob.cpp)"]
        JAVA["Java JDK 25 Disruptor & FIX 4.2/4.4<br/>(execution/java_gateway/ — Paper/Sim)"]
        BROKERS["Broker Adapters<br/>Paper · Alpaca · IBKR · FIX"]
        RECON["Three-Way Reconciliation<br/>(execution/reconciliation/)"]
    end

    subgraph Persistence["Persistence & Governance Plane ($DELTA_HOME / ~/.delta)"]
        OMSSQL["SQLite WAL: oms_gateway_intents"]
        OUTCOMES["SQLite WAL: cli_learning_outcomes<br/>(SHA-256 Hash-Chained)"]
        AUDIT["SHA-256 Compliance Audit Log<br/>(governance/compliance.py)"]
        VAULT["Encrypted Credentials Vault<br/>(vault.bin / vault.salt)"]
    end

    TUI <-->|"JSON-RPC 2.0"| BRIDGE
    CLI --> BRIDGE
    REPL --> BRIDGE
    CLI --> MCP
    BRIDGE --> PIPE
    BRIDGE --> OMS
    BRIDGE --> KILL
    PIPE --> OMS
    OMS --> SAFETY
    SAFETY --> KILL
    PIPE --> WF
    PIPE --> PRISK
    WF --> STYLE
    PIPE --> NCM
    NCM --> FM
    NCM --> SIMD
    PIPE --> PIT
    PIT --> SM
    PIT --> CAL
    CLI --> OSINT
    PIPE --> CORERS
    CORERS --> CPPLOB
    OMS --> BROKERS
    OMS --> JAVA
    BROKERS --> RECON
    OMS --> OMSSQL
    CLI --> OUTCOMES
    OMS --> AUDIT
    CLI --> VAULT
```

---

## 2. Bounded Contexts & Dependency Architecture

Enforces strict unidirectional dependency flow (`tui -> controllers -> domain`, never reverse) per `docs/SYSTEM_ARCHITECTURE.md` and `docs/adr/0002-bounded-contexts.md`.

```mermaid
flowchart LR
    TUI["tui/ & apps/cli/"] --> CTRL["delta_os/ (Runtime, Bridge, REPL)"]
    CTRL --> DATA["data/ (PIT, Security Master, Calendars)"]
    CTRL --> ALPHA["research/ & finance_model/ (Alpha, Walk-Forward, NCM)"]
    CTRL --> WORLD["world/ & world_model/ (Regime & Macro)"]
    ALPHA --> PORT["portfolio/ & research/real_loop/portfolio_risk.py"]
    PORT --> RISK["risk/ & governance/ (RiskFirewall, KillSwitch)"]
    RISK --> EXEC["core/oms/ & execution/ (OrderGateway, Brokers, Reconcile)"]
    DATA --> DOMAIN["core/domain/ (Canonical Contracts)"]
    ALPHA --> DOMAIN
    PORT --> DOMAIN
    RISK --> DOMAIN
    EXEC --> DOMAIN
    EXEC --> STORE["storage/ & learning/ (EventStore, SQLite WAL, SHA-256)"]
```

---

## 3. UML Class Diagram — Core Domain, Canonical Pipeline & OMS

```mermaid
classDiagram
    direction TB

    class OrderSide {
        <<enumeration>>
        BUY
        SELL
    }

    class OrderType {
        <<enumeration>>
        MARKET
        LIMIT
        STOP
        STOP_LIMIT
    }

    class TimeInForce {
        <<enumeration>>
        DAY
        GTC
        IOC
        FOK
    }

    class OrderStatus {
        <<enumeration>>
        CREATED
        VALIDATED
        RISK_APPROVED
        SUBMITTED
        ACKNOWLEDGED
        PARTIALLY_FILLED
        FILLED
        CANCEL_PENDING
        CANCELLED
        REJECTED
        EXPIRED
        FAILED
        UNKNOWN
    }

    class MarketRegime {
        <<enumeration>>
        TRENDING_UP
        TRENDING_DOWN
        MEAN_REVERTING
        HIGH_VOLATILITY
        CRISIS
    }

    class SevenTimestamps {
        +datetime t_event
        +datetime t_published
        +datetime t_available
        +datetime t_decision
        +datetime t_execution
        +datetime t_fill
        +datetime t_settled
    }

    class Order {
        +UUID order_id
        +str idempotency_key
        +str instrument_id
        +OrderSide side
        +Decimal quantity
        +OrderType order_type
        +TimeInForce time_in_force
        +Decimal limit_price
        +Decimal stop_price
        +OrderStatus status
        +transition(next_status)
    }

    class GatewayDecision {
        +bool approved
        +Order order
        +tuple~str~ reasons
        +str risk_decision_id
        +dict audit_entry
        +bool submitted
    }

    class OrderGateway {
        +RiskFirewall firewall
        +list~dict~ audit_log
        +bool require_role
        +Path persist_path
        -_pending_reconciliation: dict
        -_submission_intents: dict
        -_open_orders: dict
        +submit(order, role, broker_submit) GatewayDecision
        +reconcile_pending() dict
        -_classify_broker_ack(ack) str
    }

    class KillSwitch {
        +bool active
        +str reason
        +trip(reason)
        +is_halted() bool
        +unlock(token, role)
    }

    class SafetyState {
        +str mode
        +AntiTiltGovernor governor
        +persist_safety_mode(mode)
        +read_persisted_safety_mode() str
    }

    class CanonicalInstitutionalPipeline {
        +float initial_cash
        +float cash
        +dict positions
        +str venue
        +bool kill_switch_halted
        +str decision_path
        +bool allow_synthetic
        +list audit_log
        +str last_audit_hash
        +run_cycle()
        +log_audit(stage, details) str
        -_kill_block_reason() str
    }

    Order --> OrderSide
    Order --> OrderType
    Order --> TimeInForce
    Order --> OrderStatus
    OrderGateway "1" *-- "1..*" Order : manages
    OrderGateway ..> GatewayDecision : returns
    OrderGateway --> KillSwitch : checks pre-network
    OrderGateway --> SafetyState : enforces mode & role
    CanonicalInstitutionalPipeline --> OrderGateway : routes orders
    CanonicalInstitutionalPipeline --> MarketRegime : classifies
    CanonicalInstitutionalPipeline ..> SevenTimestamps : enforces PIT
```

---

## 4. UML Class Diagram — Native Rust (`core_rs`) Fixed-Point & Execution Engine

```mermaid
classDiagram
    direction LR

    class Price {
        +i64 raw_ticks
    }

    class Qty {
        +i64 raw_units
    }

    class Money {
        +i128 raw_micros
    }

    class Side {
        <<enumeration>>
        Buy
        Sell
    }

    class RejectReason {
        <<enumeration>>
        KillSwitchActive
        MaxNotionalExceeded
        MaxPositionExceeded
        StaleMarketData
        InvalidPrice
        InvalidQty
    }

    class OrderBook {
        +update(BookUpdate)
        +best_bid() Option~Price~
        +best_ask() Option~Price~
        +imbalance_ratio() f64
    }

    class BarAggregator {
        +BarRule rule
        +on_tick(Tick) Option~Bar~
    }

    class RiskGate {
        +RiskLimits limits
        +bool kill_switch
        +check_order(Order, PortfolioLedger) Result~(), RejectReason~
    }

    class PortfolioLedger {
        +Money cash
        +HashMap~String, Position~ positions
        +apply_fill(Fill)
    }

    class ExecutionSimulator {
        +FeeSchedule fees
        +simulate_fill(Order, OrderBook) Option~Fill~
    }

    class BatchBacktestResult {
        +f64 net_return
        +f64 sharpe
        +f64 max_drawdown
    }

    RiskGate --> RejectReason : returns on veto
    RiskGate --> PortfolioLedger : reads exposure
    ExecutionSimulator --> OrderBook : matches against
    ExecutionSimulator --> PortfolioLedger : updates on fill
    OrderBook --> Price
    PortfolioLedger --> Money
    ExecutionSimulator ..> BatchBacktestResult : produces
```

---

## 5. UML Sequence Diagram — Fail-Closed Order Lifecycle & Three-Way Reconciliation

```mermaid
sequenceDiagram
    autonumber
    actor Operator as Trader / CLI / TUI
    participant Safety as SafetyState & KillSwitch
    participant OMS as OrderGateway (core/oms/gateway.py)
    participant Firewall as RiskFirewall
    participant DB as SQLite WAL (oms_gateway_intents)
    participant Broker as Broker Adapter (Paper / Alpaca / IBKR / FIX)
    participant Recon as Three-Way Reconciliation
    participant Audit as SHA-256 Compliance Log

    Operator->>OMS: submit(Order, idempotency_key, role)
    OMS->>Safety: check KillSwitch & SafetyMode
    alt KillSwitch HALTED or LIVE Prohibited
        Safety-->>OMS: BLOCKED (ERR_LIVE_PROHIBITED / HALTED)
        OMS-->>Operator: GatewayDecision(approved=False, submitted=False)
    else Safety OK
        OMS->>DB: check idempotency_key (deduplication)
        alt Duplicate Key
            DB-->>OMS: existing intent
            OMS-->>Operator: return cached GatewayDecision
        else New Intent
            OMS->>Firewall: validate(order, notional, leverage, staleness, price_band)
            alt Risk Veto
                Firewall-->>OMS: Reject(reasons)
                OMS->>Audit: log_rejection(SHA-256)
                OMS-->>Operator: GatewayDecision(approved=False, reasons)
            else Risk Approved
                OMS->>DB: persist intent (status=RISK_APPROVED)
                OMS->>Broker: submit_order(order)
                Broker-->>OMS: ack (broker_order_id, status)
                OMS->>OMS: _classify_broker_ack(ack)
                alt ack == "accepted"
                    OMS->>DB: update status=ACKNOWLEDGED / FILLED
                else ack == "unknown" (missing order_id or malformed)
                    OMS->>DB: mark UNKNOWN -> _pending_reconciliation
                end
                OMS->>Recon: reconcile(OMS vs Broker vs Ledger)
                Recon->>Audit: append hash-chained reconciliation record
                OMS-->>Operator: GatewayDecision(approved=True, submitted=True)
            end
        end
    end
```

---

## 6. UML Sequence Diagram — TUI / CLI JSON-RPC 2.0 Priority Kill-Switch & Dispatch

```mermaid
sequenceDiagram
    autonumber
    participant TUI as Rust Ratatui TUI (tui/src/app.rs)
    participant Bridge as JSON-RPC 2.0 Bridge (delta_os/bridge.py)
    participant Priority as Priority Lane (Non-Blocking)
    participant Worker as Work Queue (get_state / dispatch / ncm)
    participant Gov as KillSwitch & Governor

    Note over TUI,Gov: Normal Telemetry & Quantitative Dispatch
    TUI->>Bridge: JSON-RPC {"method": "get_state", "id": 1}
    Bridge->>Worker: route to _handle_work
    Worker-->>Bridge: runtime snapshot (mode, positions, provenance)
    Bridge-->>TUI: JSON-RPC Response (id=1)

    TUI->>Bridge: JSON-RPC {"method": "ncm_generate", "params": {...}, "id": 2}
    Bridge->>Worker: run NCM discrete trajectory (SIMD)
    Worker-->>Bridge: discrete regime trajectory (execution_eligibility=False)
    Bridge-->>TUI: JSON-RPC Response (id=2)

    Note over TUI,Gov: Emergency Kill-Switch (Bypasses LLM & Work Queue)
    TUI->>Bridge: JSON-RPC {"method": "kill_switch", "id": 99}
    Bridge->>Priority: intercept on priority lane (no queue wait)
    Priority->>Gov: trip KillSwitch -> persist HALTED mode
    Gov-->>Priority: HALTED confirmed
    Priority-->>Bridge: {"status": "HALTED"}
    Bridge-->>TUI: JSON-RPC Response (id=99) -> Status Bar [HALTED]
```

---

## 7. UML State Machine Diagram — Order Lifecycle & System Safety Modes

### 7.1 Canonical Order State Machine (`core/domain/order.py`)

```mermaid
stateDiagram-v2
    [*] --> CREATED
    CREATED --> VALIDATED : schema & PIT pass
    CREATED --> REJECTED : invalid schema

    VALIDATED --> RISK_APPROVED : RiskFirewall pass
    VALIDATED --> REJECTED : RiskFirewall veto / KillSwitch

    RISK_APPROVED --> SUBMITTED : sent to Broker
    RISK_APPROVED --> REJECTED : pre-send abort

    SUBMITTED --> ACKNOWLEDGED : valid broker_order_id
    SUBMITTED --> UNKNOWN : malformed ack / timeout
    SUBMITTED --> REJECTED : broker reject
    SUBMITTED --> FAILED : transport error

    UNKNOWN --> ACKNOWLEDGED : reconciliation match
    UNKNOWN --> FILLED : reconciliation fill
    UNKNOWN --> CANCELLED : reconciliation cancel

    ACKNOWLEDGED --> PARTIALLY_FILLED : partial fill
    ACKNOWLEDGED --> FILLED : full fill
    ACKNOWLEDGED --> CANCEL_PENDING : cancel requested
    ACKNOWLEDGED --> EXPIRED : TIF expired

    PARTIALLY_FILLED --> FILLED : remaining filled
    PARTIALLY_FILLED --> CANCEL_PENDING : cancel requested

    CANCEL_PENDING --> CANCELLED : cancel confirmed
    CANCEL_PENDING --> FILLED : race fill

    FILLED --> [*]
    CANCELLED --> [*]
    REJECTED --> [*]
    EXPIRED --> [*]
    FAILED --> [*]
```

### 7.2 System Safety & Execution Modes

```mermaid
stateDiagram-v2
    [*] --> RESEARCH : default offline/walk-forward
    RESEARCH --> SIMULATION : backtest / synthetic SIM
    SIMULATION --> PAPER : paper broker router
    PAPER --> SHADOW : live-data shadow soak

    RESEARCH --> HALTED : KillSwitch / Sentinel DD breach
    PAPER --> HALTED : KillSwitch / Sentinel DD breach
    SHADOW --> HALTED : KillSwitch / Sentinel DD breach

    HALTED --> PAPER : unlock(DELTA_UNLOCK_TOKEN, Role.RISK_OFFICER)
    SHADOW --> LIVE : Gated (ERR_LIVE_PROHIBITED until R2-R10 sign-off)
```

---

## 8. UML Activity Diagram — 12-Stage Canonical Loop & Point-in-Time (PIT) Boundary

Enforces $t_{\text{event}} \le t_{\text{published}} \le t_{\text{available}} \le t_{\text{decision}} \le t_{\text{execution}}$ across every decision boundary.

```mermaid
flowchart LR
    S1["1. Market Data<br/>QuoteFrame / L2"] --> S2["2. PIT Validation<br/>t_avail <= t_dec"]
    S2 --> S3["3. Feature Kernels<br/>RSI, MACD, ATR, VWAP"]
    S3 --> S4["4. Alpha Signals<br/>Lasso / Neural / Factor"]
    S4 --> S5["5. Return Forecast<br/>Walk-Forward Purged"]
    S5 --> S6["6. Regime Detection<br/>NCM 19-Regime / Macro"]
    S6 --> S7["7. Portfolio Alloc<br/>Water-Filling Simplex Cap"]
    S7 --> S8["8. Pre-Trade Risk<br/>RiskFirewall & KillSwitch"]
    S8 --> S9["9. OMS Gateway<br/>Idempotency & Role Check"]
    S9 --> S10["10. Broker Routing<br/>Paper / Alpaca / IBKR / FIX"]
    S10 --> S11["11. Fill & Cost<br/>Almgren-Chriss / Slippage"]
    S11 --> S12["12. Reconcile & Audit<br/>3-Way + SHA-256 Chain"]
```

---

## 9. Entity-Relationship (ER) Diagram — Durable OMS & Hash-Chained Outcome Ledgers

```mermaid
erDiagram
    OMS_GATEWAY_INTENTS {
        TEXT idempotency_key PK
        TEXT order_id
        TEXT instrument_id
        TEXT side
        TEXT quantity
        TEXT order_type
        TEXT time_in_force
        TEXT limit_price
        TEXT stop_price
        TEXT status
        TEXT reserved_notional
        INTEGER state_version
    }

    CLI_LEARNING_OUTCOMES {
        INTEGER sequence PK
        TEXT event_id UK
        TEXT timestamp_utc
        TEXT previous_hash
        TEXT event_json
        TEXT event_hash
    }

    CHECKPOINT_SIGNATURE {
        INTEGER sequence FK
        TEXT event_hash
        INTEGER count
        TEXT hmac_sha256_sig
    }

    CLI_LEARNING_OUTCOMES ||--o| CHECKPOINT_SIGNATURE : "signed by"
    OMS_GATEWAY_INTENTS }o--|| CLI_LEARNING_OUTCOMES : "attributes outcome"
```

---

## 10. UML Deployment & Process Topology Diagram

```mermaid
flowchart TB
    subgraph Host["Local Workstation / Trading Host ($DELTA_HOME = ~/.delta)"]
        subgraph Term["Terminal / Operator Shell"]
            TUI_BIN["delta-tui (Rust Binary)<br/>cargo run --manifest-path tui/Cargo.toml"]
            CLI_BIN["delta CLI (Python)<br/>python -m apps.cli.main"]
        end

        subgraph Daemons["Background & Protocol Processes"]
            BRIDGE_PROC["delta_os.bridge<br/>127.0.0.1:8765 (HTTP/JSON-RPC 2.0)"]
            SENTINEL_PROC["DeltaSentinel Daemon<br/>daemon.pid · daemon.log · service_config.json"]
            MCP_PROC["delta mcp<br/>Stdio JSON-RPC 2.0"]
            JAVA_PROC["Java Execution Plane (Optional Sim)<br/>JDK 25 LMAX Disruptor + FIX 4.2/4.4"]
        end

        subgraph Storage["Durable Local State (~/.delta/)"]
            SQLITE_OMS["oms.sqlite3 (WAL)"]
            SQLITE_OUT["cli_outcomes.db (WAL + HMAC)"]
            SESS["session.json"]
            VAULT_FILE["vault.bin + vault.salt"]
        end
    end

    subgraph External["External Venues & Data Sources"]
        MKT["Market Data & SEC EDGAR / FRED"]
        BRK["Paper Engine / Alpaca / IBKR / FIX"]
    end

    TUI_BIN <-->|"Loopback JSON-RPC"| BRIDGE_PROC
    CLI_BIN --> BRIDGE_PROC
    CLI_BIN --> SQLITE_OUT
    CLI_BIN --> VAULT_FILE
    CLI_BIN --> SESS
    BRIDGE_PROC --> SQLITE_OMS
    SENTINEL_PROC -->|"Drawdown Breach -> HALT"| SQLITE_OMS
    SENTINEL_PROC --> BRK
    BRIDGE_PROC --> BRK
    BRIDGE_PROC --> MKT
    BRIDGE_PROC -.->|"Paper/Sim Lane"| JAVA_PROC
```
