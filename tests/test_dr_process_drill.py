"""Real subprocess termination and recovery; paper fixtures only."""
import json
from pathlib import Path

import pytest

from scripts.dr_process_drill import _recover, run


def test_actual_process_crash_replays_all_acknowledged_records(tmp_path):
    report = run(tmp_path, n_orders=10)
    assert report["verdict"] == "PASS"
    assert report["process_terminated"] is True
    assert report["worker_exit_code"] != 0
    assert report["recovered_in_new_process"] is True
    assert report["rpo_lost_lines"] == 0
    assert report["reconcile_clean"] and report["tamper_refused"]
    assert report["filled"] == 8 and report["cancelled_unsent"] == 2
    assert report["live_broker_submissions"] == 0
    artifact = Path(report["artifact"])
    persisted = json.loads(artifact.read_text(encoding="utf-8"))
    assert persisted["scope"] == "PAPER_FIXTURE" and persisted["hash"]
    # Changed evidence is refused before another append can occur.
    journal = artifact.parent / "oms.jsonl"
    before = journal.read_bytes()
    (artifact.parent / "broker-fixture.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError, match="evidence changed"):
        _recover(artifact.parent)
    assert journal.read_bytes() == before


@pytest.mark.parametrize("count", [0, -1, 1001, True, 1.5])
def test_invalid_drill_sizes_create_no_artifacts(tmp_path, count):
    with pytest.raises(ValueError):
        run(tmp_path, n_orders=count)
    assert not list(tmp_path.iterdir())
