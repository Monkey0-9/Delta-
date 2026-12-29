"""Latency certification must exercise full approvals, not malformed requests."""
from scripts.bench_certify import bench_firewall


def test_benchmark_exercises_authorized_paper_orders():
    result = bench_firewall(20)
    assert result["approved"] == result["n"] == 20
    assert "PAPER_FIXTURE" in result["workload"]
    assert result["target_us"] == 7.0
    assert (result["verdict"] == "PASS") == (result["p99_us"] <= result["target_us"])
