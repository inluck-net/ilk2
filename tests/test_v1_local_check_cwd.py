"""V1 local_checks: an explicit `cwd:` is kept, and fields the importer would ignore are refused
(inluck-net/ilk2#26).

Before: only `command` and an *adjacent* `timeout` were read. `command`, then `cwd: cli`, then
`timeout: 900` imported as cwd `.` and timeout 600, so a workspace-member check ran the root
suite. Every repository and home here is synthetic and owned by the test.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from ilk2 import batches, cli, gitops, plans

from conftest import PY_BIN


def _step(block: str, fm_checks: str = "") -> str:
    fm = f"local_checks:\n{fm_checks}" if fm_checks else ""
    return (f"---\nplan: member\n{fm}scope_paths:\n  - \"cli/calc.py\"\n---\n\n## Steps\n\n"
            f"### Step 0 — member\n```yaml\nlocal_checks:\n{block}```\n")


def _gates(text: str) -> list[plans.Gate]:
    return plans.parse_v1_subplan(text).steps[0].gates


def _problems(text: str) -> list[str]:
    return plans.check(plans.BatchSpec(plans=[plans.parse_v1_subplan(text)]))


# -- the importer -----------------------------------------------------------------------------

def test_cwd_and_a_non_adjacent_timeout_are_both_kept():
    # The issue's reproduction: on 0.3.148 this imported as cwd '.' and timeout 600.
    g = _gates(_step('  - command: python3 -c "pass"\n    cwd: cli\n    timeout: 900\n'))
    assert [(x.command, x.cwd, x.cap_s, x.from_v1) for x in g] == [
        (["python3", "-c", "pass"], "cli", 900, True)]


def test_quoted_and_dotted_member_paths_normalise():
    g = _gates(_step('  - command: python3 -c "pass"\n    cwd: "packages/web app"\n'
                     "  - command: python3 -c pass\n    cwd: 'cli'\n    timeout: 30\n"
                     "  - command: python3 -c pass\n    cwd: ./cli/\n"
                     "  - cwd: cli\n    command: python3 -c pass\n"))
    assert [(x.cwd, x.cap_s) for x in g] == [("packages/web app", 600), ("cli", 30), ("cli", 600),
                                             ("cli", 600)]


def test_without_cwd_the_gate_stays_at_the_root_with_env_and_timeout():
    g = _gates(_step("  - command: TZ=UTC python3 -m pytest -q tests/test_a.py\n    timeout: 120\n"))
    assert [(x.cwd, x.cap_s, x.env, x.adapter) for x in g] == [(".", 120, {"TZ": "UTC"}, "pytest")]


def test_a_plan_wide_check_keeps_its_cwd_env_and_plan_wide_flag():
    text = ("---\nplan: pw\nlocal_checks:\n  - command: TZ=UTC python3 -m pytest -q tests\n"
            "    cwd: cli\n    timeout: 450\nscope_paths:\n  - \"cli/a.py\"\n---\n\n## Steps\n\n"
            "### Step 0\n\nDo it.\n")
    (g,) = _gates(text)
    assert (g.cwd, g.cap_s, g.env, g.plan_wide, g.from_v1) == ("cli", 450, {"TZ": "UTC"}, True, True)
    assert _problems(text) == []


@pytest.mark.parametrize("field", ["shell: bash", "env: {A: b}", "workdir: cli", "name: unit"])
def test_an_unsupported_field_is_a_submission_problem(field):
    text = _step(f'  - command: python3 -c "pass"\n    cwd: cli\n    {field}\n')
    probs = _problems(text)
    key = field.split(":")[0]
    assert any(f"unsupported field {key!r}" in p and "step 0" in p for p in probs), probs


def test_an_unknown_field_does_not_fall_back_to_an_earlier_block_or_the_plan_wide_checks():
    good = '  - command: python3 -c "pass"\n'
    text = _step(good, fm_checks="  - command: python3 -m pytest -q tests\n").replace(
        "```\n", "```\nCorrected:\n```yaml\nlocal_checks:\n"
                 "  - command: python3 -c pass\n    workdir: cli\n```\n", 1)
    probs = _problems(text)
    assert any("unsupported field 'workdir'" in p for p in probs), probs


@pytest.mark.parametrize("dup", ["    cwd: cli\n    cwd: web\n", "    timeout: 5\n    timeout: 9\n"])
def test_a_duplicate_field_is_a_submission_problem(dup):
    probs = _problems(_step(f'  - command: python3 -c "pass"\n{dup}'))
    assert any("duplicate field" in p for p in probs), probs


@pytest.mark.parametrize("cwd", ["/tmp", "~/x", "../x", "cli/../../x", "cli/..", '""', "a\\b"])
def test_an_unsafe_cwd_is_a_submission_problem(cwd):
    probs = _problems(_step(f'  - command: python3 -c "pass"\n    cwd: {cwd}\n'))
    assert any("cwd" in p and "step 0" in p for p in probs), probs


def test_a_bad_timeout_is_a_submission_problem_not_600():
    probs = _problems(_step('  - command: python3 -c "pass"\n    cwd: cli\n    timeout: 15m\n'))
    assert any("timeout" in p for p in probs), probs


def test_bad_quoting_with_an_unknown_field_is_not_dropped_silently():
    # The corrected-block compatibility drops a block that does not split; a block that also
    # carries an unknown execution field is reported instead.
    text = _step('  - command: "python3 -c "import sys\n    workdir: cli\n').replace(
        "```\n", "```\nCorrected:\n```yaml\nlocal_checks:\n  - command: python3 -c pass\n```\n", 1)
    assert any("unsupported field 'workdir'" in p for p in _problems(text))


def test_the_documented_compatibility_cases_still_hold():
    # bad quoting then a corrected block (gh-resolve 2026-10-02f): the corrected one, no problem
    text = ("---\nplan: up\n---\n\n## Steps\n\n### Step 0: pins\n"
            '```yaml\nlocal_checks:\n  - command: "python3 -c "import sys""\n```\n'
            "Corrected:\n"
            '```yaml\nlocal_checks:\n  - command: "python3 -c \\"import sys\\""\n    timeout: 120\n```\n')
    assert [(g.command, g.cap_s, g.cwd) for g in _gates(text)] == [
        (["python3", "-c", "import sys"], 120, ".")]
    assert _problems(text) == []
    # a valid empty placeholder in the frontmatter, and prose bullets after an unfenced block
    text = ("---\nplan: e\nlocal_checks: []\n---\n\n## Steps\n\n### Step 0 — x\n"
            "local_checks:\n  - command: python3 -c pass\n    timeout: 60\n\n"
            "- Note: this bullet is prose\n- Implement it.\n")
    assert [(g.command, g.cap_s) for g in _gates(text)] == [(["python3", "-c", "pass"], 60)]
    assert _problems(text) == []


# -- submit and run, through the real entry points ---------------------------------------------

def _member_repo(ilk, extra: dict[str, str] | None = None) -> Path:
    witness = ilk.tmp / "witness"
    witness.mkdir()
    # Collecting a module leaves <name>-collected; running its test leaves <name>.
    write = ("import pathlib\npathlib.Path({p!r} + '-collected').write_text('x')\n"
             "def _ran():\n    pathlib.Path({p!r}).write_text('ran')\n")
    files = {
        # The root suite: a member check that borrows it would leave the root witness.
        "package.json": json.dumps({"scripts": {"test": "python -m pytest -q -p no:cacheprovider tests"}}),
        "tests/test_root.py": write.format(p=str(witness / "root")) + "def test_root():\n    _ran()\n",
        "cli/package.json": json.dumps({"scripts": {"test": "python -m pytest -q -p no:cacheprovider tests"}}),
        "cli/calc.py": "def add(a, b):\n    raise NotImplementedError\n",
        "cli/tests/conftest.py": "import sys, os\nsys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))\n",
        "cli/tests/test_member.py": write.format(p=str(witness / "member")) +
        "from calc import add\n\ndef test_add():\n    _ran()\n    assert add(2, 3) == 5\n",
    }
    files.update(extra or {})
    ilk.make_repo(files)
    ilk.project()
    return witness


def _check(ilk, tmp_path, text: str, capsys) -> tuple[int, dict]:
    f = tmp_path / "2026-12-12-member.md"
    f.write_text(text)
    capsys.readouterr()
    rc = cli.main(["submit", str(f), "--project", "proj", "--check"])
    return rc, json.loads(capsys.readouterr().out)


def test_a_member_script_resolves_at_the_member(ilk, tmp_path, capsys):
    _member_repo(ilk)
    rc, out = _check(ilk, tmp_path, _step("  - command: npm test\n    cwd: cli\n    timeout: 900\n"), capsys)
    assert rc == 0, out
    spec = plans.BatchSpec(plans=[plans.parse_v1_subplan(
        _step("  - command: npm test\n    cwd: cli\n    timeout: 900\n"))])
    batches.resolve_scripts(spec, ilk.repo, gitops.rev(ilk.repo, "HEAD"))
    (g,) = spec.plans[0].steps[0].gates
    assert (g.adapter, g.cwd, g.cap_s, g.script, g.command[-1]) == ("pytest", "cli", 900, "test", "tests")


def test_a_missing_member_is_refused_and_does_not_borrow_the_root_suite(ilk, tmp_path, capsys):
    witness = _member_repo(ilk)
    rc, out = _check(ilk, tmp_path, _step("  - command: npm test\n    cwd: nope\n"), capsys)
    assert rc == 2 and any("nope" in p for p in out["problems"]), out
    assert not list(witness.iterdir())       # neither suite was collected or run


def test_a_cwd_that_is_a_file_or_leaves_through_a_symlink_is_refused(ilk, tmp_path, capsys):
    _member_repo(ilk)
    os.symlink("..", ilk.repo / "up")
    ilk.git(ilk.repo, "add", "up")
    ilk.git(ilk.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "link")
    for cwd in ("up", "up/consumer", "cli/calc.py"):
        rc, out = _check(ilk, tmp_path, _step(f"  - command: python3 -c pass\n    cwd: {cwd}\n"), capsys)
        assert rc == 2 and any(cwd in p for p in out["problems"]), (cwd, out)


def test_an_unsupported_field_is_refused_at_submit(ilk, tmp_path, capsys):
    _member_repo(ilk)
    rc, out = _check(ilk, tmp_path, _step("  - command: npm test\n    workdir: cli\n"), capsys)
    assert rc == 2 and any("unsupported field 'workdir'" in p for p in out["problems"]), out


def test_the_member_test_actually_runs_in_a_driven_batch(ilk):
    witness = _member_repo(ilk)
    text = _step("  - command: npm test\n    cwd: cli\n    timeout: 900\n")
    bid = batches.submit(ilk.s, "proj", plans.BatchSpec(plans=[plans.parse_v1_subplan(text)],
                                                        source="v1-markdown"))
    snap = json.loads(ilk.s.get("batches", bid)["snapshot"])
    g = snap["plans"][0]["steps"][0]["gates"][0]
    assert (g["cwd"], g["cap_s"], g["adapter"], g["from_v1"]) == ("cli", 900, "pytest", True)
    ilk.script([{"write": "cli/calc.py", "text": "def add(a, b):\n    return a + b\n"}])
    assert ilk.drive_inprocess(bid) == "shipped"
    assert (witness / "member").read_text() == "ran"
    assert sorted(x.name for x in witness.iterdir()) == ["member", "member-collected"]


def test_submit_help_advertises_the_capability(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--api-version", "1", "submit", "--help"])
    assert e.value.code == 0
    assert "v1-local-checks-cwd" in capsys.readouterr().out
