import csv
import os

import pytest

from playground.contracts import Request
from playground.reports import export_evals


@pytest.mark.parametrize("modes", [("instant",), ("crash",), ("cutoff",)])
def test_report__normal_or_abandoned_attempt__private_terminal_summary(rig, modes):
    result = rig(actions=[Request("synthetic")], modes=modes)
    report = rig.store.read("attempt-1")["report"]
    assert report["project"] == "pascals-playground"
    assert report["outcome"] == result["outcome"]
    assert report["end"] is not None
    assert report["grade"] == result["written_grade"]
    assert not (rig.store.root / "playground-evals.csv").exists()


def test_evals__opt_in_export__isolated_and_idempotent(rig, tmp_path):
    original = tmp_path / "original-evals.jsonl"
    original.write_text("original results\n")
    rig()
    path = export_evals(rig.store, "attempt-1")
    export_evals(rig.store, "attempt-1")
    rows = list(csv.DictReader(path.read_text().splitlines()))
    assert len(rows) == 1 and rows[0]["run_id"] == "attempt-1"
    assert rows[0]["failure_reason"] == ""
    assert "builder=fake-local@digest-1" in rows[0]["condition"]
    assert path.parent == rig.store.root
    assert path.stat().st_mode & 0o077 == 0
    assert original.read_text() == "original results\n"


def test_evals__legacy_terminal_snapshot__derives_summary_without_rewriting(rig):
    rig()
    original_read = rig.store.read

    class LegacyRecords:
        root = rig.store.root

        def read(self, attempt_id):
            record = original_read(attempt_id)
            del record["report"]
            return record

    path = export_evals(LegacyRecords(), "attempt-1")
    rows = list(csv.DictReader(path.read_text().splitlines()))
    assert rows[0]["failure_reason"] == ""
    assert "report" in original_read("attempt-1")


@pytest.mark.parametrize("link", ["symbolic", "hard"])
def test_evals__destination_links_to_original__refuses_without_writing(rig, tmp_path, link):
    original = tmp_path / "original-evals.jsonl"
    original.write_text("original results\n")
    path = rig.store.root / "playground-evals.csv"
    if link == "symbolic":
        path.symlink_to(original)
    else:
        os.link(original, path)
    rig()
    with pytest.raises((OSError, ValueError)):
        export_evals(rig.store, "attempt-1")
    assert original.read_text() == "original results\n"
