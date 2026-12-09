"""A measured test report outranks words printed by a test, not runner exit codes."""
import json
import subprocess
import sys
from pathlib import Path

import pytest

from ilk2 import gates
from ilk2.gates.env import pinned_env
from ilk2.plans import Gate


@pytest.mark.parametrize("phrase", ["command not found", "No module named pytest"])
@pytest.mark.parametrize("fails", [True, False])
def test_real_pytest_report_outranks_test_output(tmp_path, phrase, fails):
    root = tmp_path / "repo"
    root.mkdir()
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    (root / "test_case.py").write_text(
        "def test_case():\n"
        f"    print({phrase!r})\n"
        + (f"    assert False, {phrase!r}\n" if fails else "    assert True\n"))
    gate = Gate(name="unit", adapter="pytest", command=[
        sys.executable, "-m", "pytest", "-q", "-s", "-p", "no:cacheprovider", "test_case.py"])
    env = pinned_env(home=tmp_path / "home", tmp=tmp_path / "tmp",
                     path_prelude=[str(Path(sys.executable).parent), "/usr/bin", "/bin"])
    result = gates.run_pytest(gate, root, env, "owned", tmp_path / "reports")
    assert result.outcome == ("fail" if fails else "pass"), result
    assert result.collected == 1
    assert len(result.failures) == int(fails)


def _report(tests=None):
    return {"tests": tests if tests is not None else [
        {"nodeid": "test_case::fails", "outcome": "failed", "message": "genuine failure"}],
        "collect_errors": []}


def _run_owned_report(monkeypatch, tmp_path, adapter, payload, *, rc=1,
                      output="command not found", capped=False):
    def process(cmd, cwd, env, cap):
        prefix = "--ilk2-report=" if adapter == "pytest" else "--outputFile="
        report = Path(next(x[len(prefix):] for x in cmd if x.startswith(prefix)))
        if payload is not None:
            report.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        return rc, output, capped, 0.01
    monkeypatch.setattr(gates, "_run", process)
    gate = Gate(name="unit", adapter=adapter,
                command=["python", "-m", "pytest"] if adapter == "pytest" else ["vitest", "run"])
    runner = gates.run_pytest if adapter == "pytest" else gates.run_vitest
    return runner(gate, tmp_path, {}, "owned", tmp_path / "reports")


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
def test_valid_report_is_a_real_failure_even_with_runner_phrase(monkeypatch, tmp_path, adapter):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, _report())
    assert result.outcome == "fail", result
    assert set(result.failures) == {"test_case::fails"}


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
@pytest.mark.parametrize("rc", [126, 127])
def test_runner_exit_codes_still_win(monkeypatch, tmp_path, adapter, rc):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, _report(), rc=rc)
    assert (result.outcome, result.reason) == ("unmeasured", "runner-not-found")


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
@pytest.mark.parametrize("payload", [None, "{truncated", {}, {"tests": ["bad"], "collect_errors": []}])
def test_missing_or_invalid_report_never_hides_a_missing_runner(monkeypatch, tmp_path, adapter, payload):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, payload)
    assert (result.outcome, result.reason) == ("unmeasured", "runner-not-found")


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
def test_empty_valid_report_cannot_pass_on_nothing(monkeypatch, tmp_path, adapter):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, _report([]), rc=0)
    assert (result.outcome, result.reason) == ("fail", "no-tests")


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
def test_signal_with_valid_report_is_still_unmeasured(monkeypatch, tmp_path, adapter):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, _report(), rc=-9)
    assert result.outcome == "unmeasured" and result.transient
    assert result.reason == "killed by signal 9"


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
def test_invalid_report_without_runner_phrase_is_unmeasured(monkeypatch, tmp_path, adapter):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, "{truncated", output="test output")
    assert result.outcome == "unmeasured"
    assert "harness-error" in result.reason


@pytest.mark.parametrize("adapter", ["pytest", "vitest"])
def test_cap_remains_unmeasured_even_with_valid_report(monkeypatch, tmp_path, adapter):
    result = _run_owned_report(monkeypatch, tmp_path, adapter, _report(), capped=True)
    assert result.outcome == "unmeasured" and result.transient
    assert "cap" in result.reason
