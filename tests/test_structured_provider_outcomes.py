"""Issue #14: only trusted terminal metadata selects infrastructure backoff."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from conftest import one_step
from ilk2.worker import Dispatch


def outcome(tmp_path, **fields):
    d = Dispatch(SimpleNamespace(returncode=1), tmp_path / "worker.jsonl", tmp_path, 0)
    d._note({"type": "result", "subtype": "success", "is_error": True,
             "result": "opaque provider failure", **fields}, .1)
    return d.outcome()


@pytest.mark.parametrize("fields", [
    {"api_error_status": 429, "api_error_type": "rate_limit_error"},
    {"api_error_status": 500}, {"api_error_status": 503}, {"api_error_status": 599},
    {"api_error": "connection_failed", "terminal_reason": "api_error"},
    {"api_error_type": "overloaded_error"},
    {"api_error_type": "rate_limit_error"},
])
def test_retryable_terminal_metadata(tmp_path, fields):
    assert outcome(tmp_path, **fields) == "api"


@pytest.mark.parametrize("fields,expected", [
    ({"is_error": False, "api_error_status": 429}, "done"),
    ({"api_error_status": 401, "api_error_type": "rate_limit_error"}, "error"),
    ({"api_error_status": 403}, "error"),
    ({"api_error_status": 400}, "error"),
    ({"api_error_status": True}, "error"),
    ({"api_error_status": "429"}, "error"),
    ({"api_error_status": {"status": 429}}, "error"),
    ({"api_error": "authentication_failed"}, "error"),
    ({"terminal_reason": "api_error"}, "error"),
    ({"result": "build failed; ordinary output was produced"}, "error"),
    ({"result": "API Error: 429"}, "api"),
    ({"is_error": False, "result": "API Error: 429"}, "done"),
    ({"result": "usage limit exhausted", "api_error_status": 429}, "quota"),
    ({"result": "API Error: 503"}, "api"),
])
def test_negative_and_legacy_contracts(tmp_path, fields, expected):
    assert outcome(tmp_path, **fields) == expected


@pytest.mark.parametrize("flag,expected", [("capped", "timeout"), ("cancelled", "cancelled")])
def test_lifecycle_precedes_provider_metadata(tmp_path, flag, expected):
    d = Dispatch(SimpleNamespace(returncode=1), tmp_path / "log", tmp_path, 0,
                 result={"is_error": True, "api_error_status": 429})
    setattr(d, flag, True)
    assert d.outcome() == expected
    d.result = None
    setattr(d, flag, False)
    assert d.outcome() == "crashed"


def replace_terminal_metadata(monkeypatch, metadata):
    original = Dispatch._note

    def note(self, ev, t):
        if ev.get("type") == "result" and ev.get("is_error"):
            ev = {**ev, "result": "opaque provider failure", **metadata}
        return original(self, ev, t)

    monkeypatch.setattr(Dispatch, "_note", note)


@pytest.mark.parametrize("metadata", [
    {"api_error_status": 429, "api_error_type": "rate_limit_error"},
    {"api_error": "connection_failed", "terminal_reason": "api_error"},
])
def test_driver_retries_without_spending_work_attempts(ilk, monkeypatch, metadata):
    from ilk2 import worker
    dispatch = worker.dispatch
    observed_partial = []

    def checking_dispatch(cfg, files, worktree, prompt, **kwargs):
        if observed_partial:
            assert (worktree / "calc.py").read_text() == "# partial work retained\n"
        observed_partial.append(True)
        return dispatch(cfg, files, worktree, prompt, **kwargs)

    monkeypatch.setattr(worker, "dispatch", checking_dispatch)
    replace_terminal_metadata(monkeypatch, metadata)
    ilk.make_repo()
    ilk.project()
    partial = {"write": "calc.py", "text": "# partial work retained\n"}
    good = {"write": "calc.py", "text": "def add(a, b):\n    return a + b\n"}
    ilk.script([partial, {"api_error": 429}], [{"api_error": 503}], [good])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    assert ilk.s.one("SELECT * FROM steps WHERE batch_id = ?", bid)["attempt_count"] == 1
    attempts = ilk.s.all("SELECT * FROM attempts ORDER BY created_at")
    assert [a["outcome"] for a in attempts] == ["api", "api", "accepted"]
    assert len([e for e in ilk.s.events_since(0) if e["kind"] == "api.backoff"]) == 2
    assert ilk.s.open_human_rows(bid) == []


@pytest.mark.parametrize("quota", [False, True])
def test_observed_terminal_shape_and_noncounting_quota(ilk, monkeypatch, tmp_path, quota):
    # Observed complete terminal key/type shape; values are synthetic. Its
    # replacement text matches neither legacy classification regex.
    metadata = json.loads((Path(__file__).parent / "fixtures" /
                           "structured-provider-429.json").read_text())
    assert outcome(tmp_path, **metadata) == "api"
    monkeypatch.setenv("ILK2_BOUNDS", '{"api_budget_per_run": 0}')
    if quota:
        metadata["result"] = "usage limit exhausted"
    replace_terminal_metadata(monkeypatch, metadata)
    ilk.make_repo()
    ilk.project()
    ilk.script([{"api_error": 429}])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == ("quota" if quota else "api")
    assert ilk.s.one("SELECT * FROM steps WHERE batch_id = ?", bid)["attempt_count"] == 0
    assert [r["reason"] for r in ilk.s.open_refusals(bid)] == ["quota" if quota else "waiting-api"]
    assert ilk.s.open_human_rows(bid) == []


def test_persistent_provider_error_stops_at_existing_api_budget(ilk, monkeypatch):
    monkeypatch.setenv("ILK2_BOUNDS", '{"api_budget_per_run": 0}')
    replace_terminal_metadata(monkeypatch, {"api_error_status": 429})
    ilk.make_repo()
    ilk.project()
    ilk.script([{"api_error": 429}])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "api"
    assert ilk.s.one("SELECT * FROM steps WHERE batch_id = ?", bid)["attempt_count"] == 0
    assert [r["reason"] for r in ilk.s.open_refusals(bid)] == ["waiting-api"]
    assert ilk.s.open_human_rows(bid) == []
    from ilk2 import clock, supervisor
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    now = clock.wall()
    monkeypatch.setattr(clock, "wall", lambda: now + sp.b.api_needs_human + 1)
    sp.check_waits()
    assert [r["reason"] for r in ilk.s.open_human_rows(bid)] == ["api"]
