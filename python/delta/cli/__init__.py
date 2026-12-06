"""Unified CLI entrypoint for DELTA (`backtest`, `validate`, `paper`, `bench`)."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Optional

import typer
from rich.console import Console
from rich.table import Table

from delta.analytics import compute_performance_metrics
from delta.config import EngineConfig, StrategyConfig
from delta.data import generate_synthetic_ohlcv, load_ohlcv_file
from delta.execution import ClientOrderIdGenerator, OrderIntent, PaperBrokerAdapter
from delta.strategy import MomentumRsiStrategy, SmaCrossoverStrategy

app = typer.Typer(name="delta-core", help="DELTA high-throughput quant CLI backed by Rust delta_py.")
console = Console()


def _build_strategy(cfg: StrategyConfig):
    if cfg.name == "momentum_rsi":
        return MomentumRsiStrategy(rsi_period=cfg.rsi_period, target_qty=cfg.target_qty)
    return SmaCrossoverStrategy(
        fast_window=cfg.fast_window,
        slow_window=cfg.slow_window,
        target_qty=cfg.target_qty,
    )


@app.command()
def validate(data_file: Path = typer.Argument(..., help="CSV or Parquet OHLCV file")) -> None:
    """Validate OHLCV schema, finite prices, and monotonic timestamps."""
    data = load_ohlcv_file(data_file)
    console.print(
        f"[green]VALID[/green] {data_file} | rows={len(data)} | "
        f"ts=[{int(data.timestamps_ns[0])}..{int(data.timestamps_ns[-1])}]"
    )


@app.command()
def backtest(
    data_file: Optional[Path] = typer.Option(None, "--data", help="CSV/Parquet OHLCV path (default: synthetic)"),
    bars: int = typer.Option(2000, "--bars", help="Synthetic bars when --data is omitted"),
    strategy_name: str = typer.Option("sma_crossover", "--strategy", help="sma_crossover|momentum_rsi"),
    initial_cash: float = typer.Option(100_000.0, "--cash"),
    fee_bps: int = typer.Option(5, "--fee-bps"),
    slippage_bps: int = typer.Option(2, "--slippage-bps"),
) -> None:
    """Run a deterministic Rust-backed backtest and print risk/performance metrics."""
    import delta_py

    eng_cfg = EngineConfig(initial_cash=initial_cash, fee_bps=fee_bps, slippage_bps=slippage_bps)
    strat_cfg = StrategyConfig(name=strategy_name)  # type: ignore[arg-type]
    strat = _build_strategy(strat_cfg)

    mkt = load_ohlcv_file(data_file) if data_file else generate_synthetic_ohlcv(n_bars=bars)
    targets = strat.generate_target_positions(mkt.closes)

    t0 = time.perf_counter()
    eq_curve, final_eq, total_fees, total_slip, fills, max_dd_bps = delta_py.run_signal_backtest(
        mkt.timestamps_ns,
        mkt.closes,
        targets,
        eng_cfg.initial_cash,
        eng_cfg.fee_bps,
        eng_cfg.slippage_bps,
        eng_cfg.risk.max_position_qty,
        eng_cfg.risk.max_order_notional,
        eng_cfg.risk.max_gross_exposure,
        eng_cfg.risk.max_drawdown_bps,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    metrics = compute_performance_metrics(
        eq_curve,
        total_fees=total_fees,
        total_slippage=total_slip,
        fill_count=fills,
    )

    table = Table(title=f"DELTA Backtest ({strat_cfg.name}, {len(mkt)} bars, {elapsed_ms:.2f} ms)")
    table.add_column("Metric", style="cyan")
    table.add_column("Value", justify="right", style="bold")
    table.add_row("Final Equity", f"${final_eq:,.2f}")
    table.add_row("Total Return", f"{metrics.total_return * 100:.2f}%")
    table.add_row("Sharpe Ratio", f"{metrics.sharpe:.3f}")
    table.add_row("Sortino Ratio", f"{metrics.sortino:.3f}")
    table.add_row("Max Drawdown", f"{metrics.max_drawdown * 100:.2f}% ({max_dd_bps} bps)")
    table.add_row("Fills / Fees / Slip", f"{fills} / ${total_fees:,.2f} / ${total_slip:,.2f}")
    console.print(table)


@app.command()
def paper(
    bars: int = typer.Option(250, "--bars"),
    initial_cash: float = typer.Option(100_000.0, "--cash"),
) -> None:
    """Run causal bar-by-bar paper execution through PaperBrokerAdapter."""
    eng_cfg = EngineConfig(initial_cash=initial_cash, mode="paper")
    broker = PaperBrokerAdapter(eng_cfg)
    strat = SmaCrossoverStrategy()
    id_gen = ClientOrderIdGenerator("paper")

    mkt = generate_synthetic_ohlcv(n_bars=bars)
    targets = strat.generate_target_positions(mkt.closes)
    fills = 0

    for i in range(len(mkt)):
        ts = int(mkt.timestamps_ns[i])
        px = float(mkt.closes[i])
        broker.on_market_price(0, ts, px)
        cur = broker.position_qty(0)
        delta = float(targets[i]) - cur
        if abs(delta) > 1e-8 and not broker.is_halted():
            side = "buy" if delta > 0 else "sell"
            oid = id_gen.next_id("SPY", ts, side, abs(delta))
            fill = broker.submit_market_order(
                oid,
                OrderIntent(symbol="SPY", symbol_id=0, ts_ns=ts, side=side, qty=abs(delta)),
            )
            if fill is not None:
                fills += 1

    console.print(
        f"[green]PAPER COMPLETE[/green] | bars={bars} | fills={fills} | "
        f"equity=${broker.equity():,.2f} | cash=${broker.cash():,.2f} | dd={broker.drawdown_bps()}bps"
    )


@app.command()
def bench(bars: int = typer.Option(100_000, "--bars")) -> None:
    """Benchmark Rust delta_py single-symbol, 10-symbol, and streaming latency percentiles."""
    import delta_py
    import numpy as np

    mkt = generate_synthetic_ohlcv(n_bars=bars)
    targets = SmaCrossoverStrategy().generate_target_positions(mkt.closes)
    sym_ids = np.ascontiguousarray(np.arange(bars, dtype=np.uint32) % 10, dtype=np.uint32)

    t0 = time.perf_counter()
    delta_py.run_signal_backtest(mkt.timestamps_ns, mkt.closes, targets)
    dt_single = time.perf_counter() - t0

    t1 = time.perf_counter()
    delta_py.run_multi_asset_backtest(mkt.timestamps_ns, sym_ids, mkt.closes, targets)
    dt_multi = time.perf_counter() - t1

    eng = delta_py.Engine(1_000_000.0)
    samples = min(bars, 2_000)
    lat_ns = []
    for i in range(samples):
        ts = int(mkt.timestamps_ns[i])
        px = float(mkt.closes[i])
        s0 = time.perf_counter_ns()
        eng.on_market_price(0, ts, px)
        if i % 10 == 0:
            eng.submit_market_order(i + 1, 0, ts, "buy" if (i // 10) % 2 == 0 else "sell", 1.0)
        lat_ns.append(time.perf_counter_ns() - s0)
    p50, p95, p99 = np.percentile(lat_ns, [50, 95, 99])

    console.print(
        f"[bold cyan]BENCH[/bold cyan] {bars:,} bars | "
        f"1-sym={dt_single * 1000:.2f}ms ({bars / max(dt_single, 1e-9):,.0f} ev/s) | "
        f"10-sym={dt_multi * 1000:.2f}ms ({bars / max(dt_multi, 1e-9):,.0f} ev/s) | "
        f"stream p50={p50:.0f}ns p95={p95:.0f}ns p99={p99:.0f}ns"
    )


@app.command()
def harness(
    bars: int = typer.Option(1_000, "--bars"),
    workers: int = typer.Option(4, "--workers"),
) -> None:
    """Run multi-parallel walk-forward research sweep (DSR) + algo execution harness."""
    from delta.harness import WalkForwardConfig, run_full_quant_harness

    mkt = generate_synthetic_ohlcv(n_bars=bars)
    wf = WalkForwardConfig(
        train_bars=max(100, bars // 3),
        test_bars=max(50, bars // 6),
        embargo_bars=5,
    )
    report = run_full_quant_harness(mkt, walk_forward=wf, max_workers=workers)

    top = report.top_candidate
    table = Table(title=f"DELTA Quant Harness ({report.candidates_evaluated} strategies, {report.elapsed_ms:.1f} ms)")
    table.add_column("Track", style="cyan")
    table.add_column("Summary", justify="right", style="bold")
    table.add_row(
        "Top Alpha (OOS+DSR)",
        f"{top.strategy_name} ({top.params_label}) | SR={top.oos_sharpe:.2f} DSR={top.deflated_sharpe:.2f} DD={top.max_drawdown*100:.1f}%",
    )
    for ar in report.algo_reports:
        table.add_row(
            f"Algo {ar.style.upper()}",
            f"filled={ar.filled_qty:.1f}/{ar.target_qty:.1f} | avg=${ar.avg_fill_price:.2f} | IS={ar.implementation_shortfall_bps:+.2f}bps",
        )
    console.print(table)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
