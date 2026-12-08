"""A project can retire a default through its journalled CLI, without moving work."""
import json
import subprocess

import pytest

from conftest import one_step
from ilk2 import cli, gitops
from ilk2.cli import main


def stale_project(ilk):
    ilk.make_repo()
    ilk.git(ilk.repo, "branch", "dev", "HEAD")
    ilk.project(concurrency_limit=2)
    ilk.s.update("projects", "proj", {"default_branch": "dev"},
                 actor="fixture", reason="retired default fixture")


@pytest.mark.parametrize("remote_only", [False, True])
@pytest.mark.parametrize("mixed", [False, True])
def test_cli_changes_future_default_and_preserves_existing_work(
        ilk, monkeypatch, capsys, remote_only, mixed):
    stale_project(ilk)
    old_batch = ilk.submit(one_step())
    old = dict(ilk.s.get("batches", old_batch))
    old_lease = dict(ilk.s.one("SELECT * FROM root_leases WHERE root = ?", old["execution_root"]))
    ilk.git(ilk.repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "--allow-empty", "-m", "new default tip")
    new_tip = ilk.git(ilk.repo, "rev-parse", "HEAD")
    origin = ilk.tmp / "origin.git"
    subprocess.run(["git", "clone", "--bare", "-q", str(ilk.repo), str(origin)], check=True)
    ilk.git(ilk.repo, "remote", "add", "origin", str(origin))
    if remote_only:
        ilk.git(ilk.repo, "branch", "-m", "retired")
        ilk.git(ilk.repo, "update-ref", "refs/remotes/origin/main", new_tip)
    before = dict(ilk.s.get("projects", "proj"))
    refs = ilk.git(ilk.repo, "show-ref")
    head = ilk.git(ilk.repo, "rev-parse", "HEAD")
    calls = []
    original = gitops.git

    def git(root, *args, **kwargs):
        calls.append(args)
        return original(root, *args, **kwargs)

    monkeypatch.setattr(gitops, "git", git)
    assignments = ["default_branch=main"] + (["concurrency_limit=3"] if mixed else [])
    assert main(["project", "set", "proj", *assignments]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["set"]["default_branch"] == "main"
    after = dict(ilk.s.get("projects", "proj"))
    assert after["default_branch"] == "main"
    assert after["version"] == before["version"] + 1
    expected_config = json.loads(before["config"])
    if mixed:
        expected_config["concurrency_limit"] = 3
    assert json.loads(after["config"]) == expected_config
    journal = ilk.s.one("SELECT * FROM transitions WHERE entity='projects' AND entity_id='proj' "
                        "ORDER BY id DESC LIMIT 1")
    assert journal["actor"] == "human" and "default_branch" in journal["to_state"]
    assert all(args[0] in ("check-ref-format", "rev-parse") for args in calls)
    assert ilk.git(ilk.repo, "show-ref") == refs
    assert ilk.git(ilk.repo, "rev-parse", "HEAD") == head
    assert dict(ilk.s.get("batches", old_batch)) == old
    assert dict(ilk.s.one("SELECT * FROM root_leases WHERE root = ?", old["execution_root"])) == old_lease
    monkeypatch.setattr(gitops, "git", original)
    spec = ilk.tmp / "spec.json"
    spec.write_text(json.dumps(one_step()))
    assert main(["submit", str(spec), "--project", "proj", "--check"]) == 0
    checked = json.loads(capsys.readouterr().out)
    assert checked["base_behind"]["default"] == "origin/main"
    assert checked["base_behind"]["commits"] == 0
    assert checked["base_behind"]["days"] == 0
    new_batch = ilk.submit(one_step())
    assert ilk.s.get("batches", new_batch)["base_commit"] == new_tip
    assert ilk.s.get("batches", old_batch)["base_commit"] == old["base_commit"]
    recorded = cli.status(ilk.s, new_batch)["batches"][0]["base_behind"]
    assert recorded["default"] == "origin/main" and recorded["tip"] == new_tip[:12]
    assert recorded["commits"] == 0 and recorded["days"] == 0


@pytest.mark.parametrize("value", [None, True, 1, [], "", "missing-branch", "../bad",
                                   "-bad", "HEAD", "main^{commit}", "bad name", "@{-1}"])
def test_invalid_default_is_atomic_with_other_assignments(ilk, capsys, value):
    stale_project(ilk)
    before = dict(ilk.s.get("projects", "proj"))
    journal_count = ilk.s.one("SELECT COUNT(*) n FROM transitions")["n"]
    assert main(["project", "set", "proj", "concurrency_limit=3",
                 "default_branch=" + json.dumps(value)]) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "rejected"
    assert dict(ilk.s.get("projects", "proj")) == before
    assert ilk.s.one("SELECT COUNT(*) n FROM transitions")["n"] == journal_count


@pytest.mark.parametrize("other", ["worker_effort=invalid", "unknown_option=3"])
def test_other_invalid_assignment_does_not_change_valid_default(ilk, capsys, other):
    stale_project(ilk)
    before = dict(ilk.s.get("projects", "proj"))
    assert main(["project", "set", "proj", "default_branch=main", other]) == 2
    capsys.readouterr()
    assert dict(ilk.s.get("projects", "proj")) == before


def test_explicit_unknown_base_never_uses_default_fallback(ilk):
    from ilk2 import batches
    stale_project(ilk)
    with pytest.raises(batches.SubmitRejected, match="not a commit"):
        ilk.submit(one_step(), base="missing-explicit-base")


def test_cli_check_explicit_unknown_revision_never_falls_back(ilk, capsys):
    stale_project(ilk)
    spec = ilk.tmp / "spec.json"
    spec.write_text(json.dumps(one_step()))
    assert main(["submit", str(spec), "--project", "proj", "--check",
                 "--base", "missing-explicit-revision"]) == 2
    assert "not a commit" in capsys.readouterr().out


def test_new_output_branch_keeps_its_existing_creation_semantics(ilk, capsys):
    # --branch names the output branch, rather than an explicit base revision.
    stale_project(ilk)
    spec = ilk.tmp / "spec.json"
    spec.write_text(json.dumps(one_step()))
    assert main(["submit", str(spec), "--project", "proj", "--check",
                 "--branch", "new-output-branch"]) == 0
    assert json.loads(capsys.readouterr().out)["ok"] is True


def test_default_branch_is_not_shadowed_by_a_same_named_tag(ilk, capsys):
    stale_project(ilk)
    ilk.git(ilk.repo, "tag", "main", "HEAD")
    ilk.git(ilk.repo, "-c", "user.name=t", "-c", "user.email=t@t",
            "commit", "--allow-empty", "-m", "branch advances past the tag")
    branch_tip = ilk.git(ilk.repo, "rev-parse", "refs/heads/main")
    assert main(["project", "set", "proj", "default_branch=main"]) == 0
    capsys.readouterr()
    bid = ilk.submit(one_step())
    assert ilk.s.get("batches", bid)["base_commit"] == branch_tip


def test_ordinary_config_update_keeps_default(ilk, capsys):
    stale_project(ilk)
    assert main(["project", "set", "proj", "concurrency_limit=3"]) == 0
    capsys.readouterr()
    project = ilk.s.get("projects", "proj")
    assert project["default_branch"] == "dev"
    assert json.loads(project["config"])["concurrency_limit"] == 3
