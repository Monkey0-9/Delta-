"""Terminate an OMS worker, then recover its durable journal in a new process.

The broker is the real PaperBroker implementation using explicit fixture prices.
Its captured fill reports are durable drill evidence, not a live broker query.
No live broker is constructed and no trading permissions are changed.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from uuid import uuid4

from delta_os.safety import atomic_write_json


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _seed(directory: Path, n_orders: int) -> None:
    from core.oms.journal import OmsJournal
    from execution.ems.adapter import ExecutionRequest
    from execution.paper.broker import PaperBroker
    from risk.kill_switch.kill_switch import KillSwitchBoard

    journal = OmsJournal(directory / "oms.jsonl")
    paper = PaperBroker({"DR-FIXTURE": 100.0}, kill_board=KillSwitchBoard())
    broker = {}
    for i in range(n_orders):
        oid = f"PROCESS-DR-{i:04d}"
        for state in ("CREATED", "VALIDATED", "RISK_APPROVED", "SUBMITTED"):
            journal.append(oid, state)
        if i % 5 == 2:
            # This fixture records positive evidence of no send, rather than
            # inferring absence from a timeout or incomplete broker response.
            broker[oid] = {"status": "NOT_SUBMITTED", "send_attempted": False}
            continue
        ack = paper.submit(ExecutionRequest(order_id=oid, asset="DR-FIXTURE", quantity=10.0))
        if not ack.accepted:
            raise RuntimeError(f"paper fixture refused {oid}")
        report = paper.execution_report(oid)
        if report.get("fill_price") != 100.0:
            raise RuntimeError(f"missing paper fill for {oid}")
        broker[oid] = {"status": "FILLED", "report": report}
        if i % 5 in (3, 4):
            journal.append(oid, "ACKNOWLEDGED")
        if i % 5 == 4:
            journal.append(oid, "FILLED")
    atomic_write_json(directory / "broker-fixture.json", broker)
    atomic_write_json(directory / "ready.json", {
        "pid": os.getpid(), "snapshot": journal.snapshot(),
        "journal_sha256": _digest(directory / "oms.jsonl"),
        "broker_sha256": _digest(directory / "broker-fixture.json"),
        "journal_lines": len((directory / "oms.jsonl").read_bytes().splitlines()),
    })
    # The supervisor kills this process while its in-memory journal is alive.
    # EOF is an aborted drill, never a successful crash simulation.
    sys.stdin.buffer.read(1)
    raise RuntimeError("worker was not terminated by the supervisor")


def _recover(directory: Path) -> dict:
    from core.oms.journal import JournalCorruption, OmsJournal, TERMINAL

    ready = json.loads((directory / "ready.json").read_text(encoding="utf-8"))
    journal_path = directory / "oms.jsonl"
    broker_path = directory / "broker-fixture.json"
    if (_digest(journal_path) != ready["journal_sha256"]
            or _digest(broker_path) != ready["broker_sha256"]):
        raise ValueError("crash evidence changed; recovery refused")
    original = journal_path.read_bytes()
    journal = OmsJournal(journal_path)
    replayed = journal.snapshot()
    if replayed != ready["snapshot"]:
        raise ValueError("cold journal replay differs from acknowledged state")
    broker = json.loads(broker_path.read_text(encoding="utf-8"))
    if set(broker) != set(replayed):
        raise ValueError("broker fixture coverage is incomplete")
    for oid, state in replayed.items():
        record = broker[oid]
        if record["status"] == "FILLED":
            if record.get("report", {}).get("order_id") != oid:
                raise ValueError("broker fill identity mismatch")
            if state == "SUBMITTED":
                journal.append(oid, "ACKNOWLEDGED")
            if state != "FILLED":
                journal.append(oid, "FILLED")
        elif record["status"] == "NOT_SUBMITTED" and record.get("send_attempted") is False:
            if state != "SUBMITTED":
                raise ValueError("unsent order has unexpected journal state")
            journal.append(oid, "CANCELLED")
        else:
            raise ValueError("unknown broker evidence; recovery refused")
    final = OmsJournal(journal_path).snapshot()
    expected = {oid: "FILLED" if row["status"] == "FILLED" else "CANCELLED"
                for oid, row in broker.items()}
    preserved = journal_path.read_bytes().startswith(original)
    tampered = directory / "oms-tampered.jsonl"
    tampered.write_bytes(journal_path.read_bytes() + b'{"seq":9999}\n')
    refused = False
    try:
        OmsJournal(tampered)
    except JournalCorruption:
        refused = True
    return {
        "recovery_pid": os.getpid(), "replay_match": replayed == ready["snapshot"],
        "committed_prefix_preserved": preserved,
        "rpo_lost_lines": 0 if preserved else ready["journal_lines"],
        "reconcile_clean": final == expected,
        "open_after": sum(state not in TERMINAL for state in final.values()),
        "filled": sum(state == "FILLED" for state in final.values()),
        "cancelled_unsent": sum(state == "CANCELLED" for state in final.values()),
        "tamper_refused": refused,
    }


def run(workdir: Path, n_orders: int = 25, timeout_s: float = 30.0) -> dict:
    if isinstance(n_orders, bool) or not isinstance(n_orders, int) or not 1 <= n_orders <= 1000:
        raise ValueError("n_orders must be an integer between 1 and 1000")
    if not 0 < timeout_s <= 300:
        raise ValueError("timeout_s must be between 0 and 300")
    from scripts.dr_drill import _emit

    directory = Path(workdir).resolve() / f"process-{uuid4().hex}"
    directory.mkdir(parents=True, exist_ok=False)
    project = Path(__file__).resolve().parents[1]
    env = dict(os.environ, DELTA_HOME=str(directory / "runtime"))
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    command = [sys.executable, "-m", "scripts.dr_process_drill", "--workdir", str(directory)]
    started = time.perf_counter()
    with (directory / "worker.log").open("w", encoding="utf-8") as log:
        process = subprocess.Popen(command + ["--worker", "seed", "--n-orders", str(n_orders)],
                                   cwd=project, env=env, stdin=subprocess.PIPE,
                                   stdout=log, stderr=log, creationflags=flags)
        try:
            deadline = time.monotonic() + timeout_s
            while not (directory / "ready.json").exists():
                if process.poll() is not None:
                    raise RuntimeError(f"seed worker failed; see {directory / 'worker.log'}")
                if time.monotonic() >= deadline:
                    raise TimeoutError("seed worker did not acknowledge durable state")
                time.sleep(.01)
            ready = json.loads((directory / "ready.json").read_text(encoding="utf-8"))
            if ready["pid"] != process.pid or process.poll() is not None:
                raise RuntimeError("seed worker not alive at crash boundary")
            recovery_started = time.perf_counter()
            process.kill()
            exit_code = process.wait(timeout=timeout_s)
            if exit_code == 0:
                raise RuntimeError("worker exited normally; no crash evidence")
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=timeout_s)
            if process.stdin:
                process.stdin.close()
        subprocess.run(command + ["--worker", "recover"], cwd=project, env=env,
                       stdout=log, stderr=log, check=True, timeout=timeout_s,
                       creationflags=flags)
    recovered = json.loads((directory / "recovery.json").read_text(encoding="utf-8"))
    rto = time.perf_counter() - recovery_started
    ok = (recovered["replay_match"] and recovered["committed_prefix_preserved"]
          and recovered["reconcile_clean"] and recovered["tamper_refused"]
          and recovered["open_after"] == 0 and rto < 60)
    artifact = {
        "drill": "oms-process-crash-recovery-v1", "scope": "PAPER_FIXTURE",
        "process_terminated": True, "termination": "TerminateProcess" if os.name == "nt" else "SIGKILL",
        "worker_pid": process.pid, "worker_exit_code": exit_code,
        "recovered_in_new_process": True, "n_orders": n_orders,
        **recovered, "rto_s": round(rto, 6), "rto_budget_s": 60,
        "wall_s": round(time.perf_counter() - started, 6),
        "live_broker_submissions": 0, "verdict": "PASS" if ok else "FAIL",
        "scope_note": "Actual worker termination and cold-process replay; durable paper broker fixture, not live broker, host power-loss or disk-failure certification.",
    }
    artifact_path = _emit(directory, "drill", artifact)
    return {**artifact, "artifact": str(artifact_path)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workdir", type=Path, default=Path("artifacts/dr-process"))
    parser.add_argument("--n-orders", type=int, default=25)
    parser.add_argument("--worker", choices=("seed", "recover"), help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.worker == "seed":
        _seed(args.workdir, args.n_orders)
    elif args.worker == "recover":
        atomic_write_json(args.workdir / "recovery.json", _recover(args.workdir))
    else:
        report = run(args.workdir, args.n_orders)
        print(json.dumps(report, indent=2))
        return 0 if report["verdict"] == "PASS" else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
