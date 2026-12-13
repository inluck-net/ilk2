"""`ilk2 gc` (docs/02 §2.7, Chad Dec 13): what it removes, what it keeps, and that a dry run
removes nothing."""

import os
import subprocess
import time
from pathlib import Path

import pytest
from conftest import one_step

from ilk2 import batches, clock, gc, gitops, lease, paths

DAY = 86400.0


@pytest.fixture(autouse=True)
def no_gh(monkeypatch):
    """No network: a branch has no PR unless a test says otherwise."""
    monkeypatch.setattr(gc, "pr_state", lambda repo, branch, url: None)


def _pushed_repo(ilk) -> Path:
    """The consumer repo with an origin that has main, so the base is on a remote."""
    ilk.make_repo()
    bare = ilk.tmp / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(bare)], check=True)
    ilk.git(ilk.repo, "remote", "add", "origin", str(bare))
    ilk.git(ilk.repo, "push", "-q", "origin", "main")
    ilk.project()
    return ilk.repo


def _batch_with_run(ilk) -> tuple[str, str, Path]:
    bid = ilk.submit(one_step())
    rid = ilk.new_run(bid)
    d = paths.run_dir(rid)
    (d / "a-1" / "logs").mkdir(parents=True)
    (d / "a-1" / "logs" / "start.jsonl").write_text("x" * 5000)
    (d / "gates").mkdir()
    (d / "gates" / "report.json").write_text("{}")
    ilk.s.update("runs", rid, {"status": "ended", "ended_at": clock.wall()}, actor="t", reason="t")
    return bid, rid, d


def _age(ilk, bid: str, seconds: float) -> None:
    """Move a batch's transitions, runs and dirs `seconds` into the past."""
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (seconds, bid))
        c.execute("UPDATE runs SET ended_at = ended_at - ?, created_at = created_at - ? WHERE "
                  "batch_id = ?", (seconds, seconds, bid))


def _set_mtime(p: Path, seconds_ago: float) -> None:
    t = time.time() - seconds_ago
    os.utime(p, (t, t))
    for c in p.iterdir():
        os.utime(c, (t, t), follow_symlinks=False)


def _paths(pl) -> set[str]:
    return {i.path for i in pl.remove}


def test_a_cancelled_batch_past_the_threshold_goes_and_a_dry_run_removes_nothing(ilk):
    _pushed_repo(ilk)
    bid, rid, run = _batch_with_run(ilk)
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    diag = gitops.add_worktree(ilk.repo, paths.diag(bid) / "abc", ilk.git(ilk.repo, "rev-parse", "HEAD"))
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)

    pl = gc.plan(ilk.s)
    own_runs = {str(paths.run_dir(r["id"])) for r in ilk.s.all(
        "SELECT id FROM runs WHERE batch_id = ?", bid) if paths.run_dir(r["id"]).exists()}
    assert str(run) in own_runs                                       # cancel may add its own run
    assert _paths(pl) == own_runs | {str(paths.diag(bid)), str(root)}
    assert sum(i.bytes for i in pl.remove) > 0
    assert run.exists() and root.exists() and diag.exists()          # dry run: nothing removed
    assert ilk.s.one("SELECT 1 FROM meta WHERE key = 'gc-last'") is None

    res = gc.apply(ilk.s, pl)
    assert res["removed"] == {"run": len(own_runs), "diag": 1, "worktree": 1}
    assert not res["failed"]
    assert not run.exists() and not root.exists() and not paths.diag(bid).exists()
    wl = ilk.git(ilk.repo, "worktree", "list")
    assert str(root) not in wl and str(diag) not in wl              # de-registered, not stale
    assert ilk.git(ilk.repo, "branch", "--list", f"ilk2/{bid}")      # the branch stays
    rows = ilk.s.all("SELECT kind, batch_id, run_id FROM gc_collected ORDER BY kind")
    assert {r["kind"] for r in rows} == {"diag", "run", "worktree"}
    assert {r["batch_id"] for r in rows} == {bid} and len(rows) == len(own_runs) + 2
    assert rid in {r["run_id"] for r in rows}
    assert gc.last(ilk.s)["bytes"] == res["bytes"] > 0
    assert ilk.s.get("batches", bid)["status"] == "cancelled"        # rows stay


def test_a_finished_batch_inside_the_threshold_stays(ilk):
    _pushed_repo(ilk)
    bid, _, run = _batch_with_run(ilk)
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 6 * DAY)
    pl = gc.plan(ilk.s)
    assert pl.remove == []
    assert {k.reason for k in pl.kept} == {"too-new"}
    assert not gc.plan(ilk.s, older_than=5 * DAY).kept                # --older-than 5d: all go
    gc.apply(ilk.s, pl)
    assert run.exists()


def test_a_parked_batch_and_a_live_run_keep_everything(ilk):
    # parked/blocked batches resume, and a resumed step reads an earlier run's session dir
    # (driver.carried_session), so nothing of a batch that is not shipped or cancelled goes
    _pushed_repo(ilk)
    bid, _, run = _batch_with_run(ilk)
    ilk.s.transition("batches", bid, "parked", actor="t", reason="t")
    _age(ilk, bid, 30 * DAY)
    pl = gc.plan(ilk.s)
    assert pl.remove == []
    assert {k.reason for k in pl.kept} == {"batch-parked"}

    bid2, _, run2 = _batch_with_run(ilk)
    live = ilk.new_run(bid2)                                          # still running
    paths.run_dir(live).mkdir(parents=True)
    batches.cancel(ilk.s, bid2, "human")
    _age(ilk, bid2, 30 * DAY)
    pl = gc.plan(ilk.s)
    assert not {str(run2), str(paths.run_dir(live))} & _paths(pl)
    assert "run-not-ended" in {k.reason for k in pl.kept}
    gc.apply(ilk.s, pl)
    assert run.exists() and run2.exists()


def test_a_worktree_with_commits_on_no_remote_stays_unless_its_pr_is_merged(ilk, monkeypatch):
    _pushed_repo(ilk)
    bid, _, run = _batch_with_run(ilk)
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    (root / "new.txt").write_text("work\n")
    ilk.git(root, "add", "new.txt")
    ilk.git(root, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "work")
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)

    pl = gc.plan(ilk.s)
    assert str(root) not in _paths(pl) and str(run) in _paths(pl)    # the run dir still goes
    kept = [k for k in pl.kept if k.path == str(root)]
    assert [k.reason for k in kept] == ["unpushed"] and "1 commit" in kept[0].detail
    gc.apply(ilk.s, pl)
    assert root.exists() and not run.exists()

    seen = []
    monkeypatch.setattr(gc, "pr_state", lambda repo, branch, url: seen.append(branch) or "MERGED")
    assert str(root) in _paths(gc.plan(ilk.s))                        # squash-merged: it goes
    assert seen == [f"ilk2/{bid}"]                                    # asked by the DB branch

    monkeypatch.setattr(gc, "pr_state", lambda repo, branch, url: "OPEN")
    assert str(root) not in _paths(gc.plan(ilk.s))
    ilk.git(root, "push", "-q", "origin", f"HEAD:refs/heads/ilk2/{bid}")
    assert str(root) in _paths(gc.plan(ilk.s))                        # pushed: it goes


def test_a_lane_worktree_is_judged_by_its_own_branch(ilk, monkeypatch):
    # lane branches are `<batch branch>--<slug>` on one lineage and `<batch id>--<slug>` on the
    # installed one (runs.lane_names): the PR is looked up by the branch the worktree has
    _pushed_repo(ilk)
    bid, _, _ = _batch_with_run(ilk)
    lane = gitops.add_worktree(ilk.repo, paths.worktrees() / f"{bid}.p", "main",
                               branch=f"{bid}--p")
    (lane / "x.txt").write_text("x\n")
    ilk.git(lane, "add", "x.txt")
    ilk.git(lane, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "lane")
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)
    seen = []
    monkeypatch.setattr(gc, "pr_state", lambda repo, branch, url: seen.append(branch))
    pl = gc.plan(ilk.s)
    assert [k.reason for k in pl.kept if k.path == str(lane)] == ["unpushed"]
    assert f"{bid}--p" in seen
    pl = gc.plan(ilk.s)
    gc.apply(ilk.s, pl)
    assert lane.exists()


def test_a_held_root_lease_or_open_delivery_keeps_the_root(ilk):
    _pushed_repo(ilk)
    bid, _, _ = _batch_with_run(ilk)
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)
    with ilk.s.tx() as c:
        c.execute("INSERT OR REPLACE INTO root_leases (root, holder, owner, generation, "
                  "updated_at) VALUES (?, 'consumer', 'gh', 7, 0)", (str(root),))
    pl = gc.plan(ilk.s)
    assert [k.reason for k in pl.kept if k.path == str(root)] == ["root-lease"]
    with ilk.s.tx() as c:
        c.execute("UPDATE root_leases SET holder = 'released' WHERE root = ?", (str(root),))
    pl = gc.plan(ilk.s)
    assert str(root) in _paths(pl)
    res = gc.apply(ilk.s, pl)
    assert not res["failed"], res
    assert not root.exists() and lease.get(ilk.s, str(root))["holder"] == "reclaimed"

    bid2, _, _ = _batch_with_run(ilk)
    root2 = Path(ilk.s.get("batches", bid2)["execution_root"])
    ilk.s.transition("batches", bid2, "shipped", actor="t", reason="t")
    ilk.s.insert("deliveries", {"id": bid2, "kind": "pr", "base": "main", "draft": 0,
                                "deliverer": "x", "status": "owed", "updated_at": 0})
    _age(ilk, bid2, 8 * DAY)
    assert [k.reason for k in gc.plan(ilk.s).kept if k.path == str(root2)] == ["open-delivery"]


def test_orphans_past_the_threshold_go_and_are_listed_apart(ilk):
    _pushed_repo(ilk)
    old_run = paths.data() / "runs" / "r-gone00000000"
    old_run.mkdir(parents=True)
    (old_run / "driver.out").write_text("x")
    new_run = paths.data() / "runs" / "r-new000000000"
    new_run.mkdir()
    old_diag = paths.data() / "diag" / "some-probe-20261107"
    old_diag.mkdir(parents=True)
    (old_diag / "f").write_text("x")
    tmp = paths.data() / "preflight-abc123"
    tmp.mkdir()
    (tmp / "f").write_text("x")
    planner = paths.data() / "rsi" / "engine-error-x-1790000000"
    (planner / "attempt").mkdir(parents=True)
    for p in (old_run, old_diag, tmp, planner):
        _set_mtime(p, 9 * DAY)
    scratch = paths.data() / "scratch" / "manual"
    scratch.mkdir(parents=True)
    _set_mtime(scratch, 90 * DAY)

    pl = gc.plan(ilk.s)
    kinds = {i.path: i.kind for i in pl.remove}
    assert kinds == {str(old_run): "orphan", str(old_diag): "orphan", str(tmp): "orphan",
                     str(planner): "planner"}
    assert "would remove orphan: 3" in gc.report(pl, None, False)
    assert all(p.exists() for p in kinds and map(Path, kinds))
    res = gc.apply(ilk.s, pl)
    assert not res["failed"], res
    assert not any(Path(p).exists() for p in kinds)
    assert new_run.exists() and scratch.exists() and paths.db().exists()


def test_remove_refuses_anything_outside_the_data_dirs(ilk, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    for p in (outside, paths.data(), paths.data() / "runs", paths.data() / "logs" / "x",
              paths.data() / "state.db"):
        with pytest.raises(ValueError):
            gc.remove(p)
    link = paths.data() / "runs" / "r-link"
    link.symlink_to(outside)
    with pytest.raises(ValueError):
        gc.remove(link)
    assert outside.exists() and paths.db().exists()


def test_cli_gc_is_a_dry_run_unless_apply(ilk, capsys):
    from ilk2 import cli
    _pushed_repo(ilk)
    bid, _, run = _batch_with_run(ilk)
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)
    assert cli.main(["gc"]) == 0
    out = capsys.readouterr().out
    n = len(ilk.s.all("SELECT 1 FROM runs WHERE batch_id = ?", bid))   # cancel adds its own
    assert f"would remove run: {n}" in out and "nothing deleted" in out and run.exists()
    assert cli.main(["gc", "--older-than", "9d"]) == 0
    assert "would remove run" not in capsys.readouterr().out
    assert cli.main(["gc", "--apply"]) == 0
    out = capsys.readouterr().out
    assert f"deleted {n} runs" in out and not run.exists()
    assert cli.parse_age("36h") == 36 * 3600 and cli.parse_age("90") == 90


def test_apply_checks_again_a_root_a_new_batch_took_after_the_plan(ilk):
    # review of #31: a rework submit reuses a finished root (batches.submit, existing branch)
    # while a long pass deletes run dirs; apply must not then delete the new batch's root
    _pushed_repo(ilk)
    bid, _, _ = _batch_with_run(ilk)
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)
    pl = gc.plan(ilk.s)
    assert str(root) in _paths(pl)
    with ilk.s.tx() as c:
        c.execute("INSERT INTO batches (id, project_id, base_commit, branch, execution_root, "
                  "status, snapshot, originals, created_at) SELECT 'b-rework', project_id, "
                  "base_commit, branch, execution_root, 'queued', snapshot, originals, ? FROM "
                  "batches WHERE id = ?", (clock.wall(), bid))
    res = gc.apply(ilk.s, pl)
    assert root.exists() and "worktree" not in res["removed"]
    assert res["kept_by_reason"].get("root-shared") == 1


def test_a_partly_removed_root_stays_reclaimed(ilk, monkeypatch):
    # as supervisor._gc_root: a root whose .git is gone is never handed back to a consumer
    _pushed_repo(ilk)
    bid, _, _ = _batch_with_run(ilk)
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    batches.cancel(ilk.s, bid, "human")
    _age(ilk, bid, 8 * DAY)
    with ilk.s.tx() as c:
        c.execute("INSERT OR REPLACE INTO root_leases (root, holder, owner, generation, "
                  "updated_at) VALUES (?, 'released', 'gh', 3, 0)", (str(root),))
    real = gc.remove

    def intact_fail(p):
        return False if p == root else real(p)
    monkeypatch.setattr(gc, "remove", intact_fail)
    res = gc.apply(ilk.s, gc.plan(ilk.s))
    assert res["failed"] and lease.get(ilk.s, str(root))["holder"] == "released"   # given back

    def partial_fail(p):
        if p == root:
            (root / ".git").unlink()
            return False
        return real(p)
    monkeypatch.setattr(gc, "remove", partial_fail)
    res = gc.apply(ilk.s, gc.plan(ilk.s))
    assert res["failed"] and lease.get(ilk.s, str(root))["holder"] == "reclaimed"  # kept


def test_cli_refuses_a_threshold_below_a_day_or_unreadable(ilk, capsys):
    from ilk2 import cli
    assert cli.main(["gc", "--older-than", "1w"]) == 2
    assert cli.main(["gc", "--older-than", "2h", "--apply"]) == 2


def test_a_run_dir_with_read_only_dirs_inside_still_goes(ilk, tmp_path):
    # chad-mbp, Dec 13: 2 of 902 run dirs held a test's read-only toolkit snapshot, and rm -rf
    # left them ("still present after rm")
    d = paths.data() / "runs" / "r-readonly0000"
    ro = d / "a-1" / "tmp" / "snapshot" / "skills"
    ro.mkdir(parents=True)
    (ro / "SKILL.md").write_text("x")
    outside = tmp_path / "outside-ro"
    outside.mkdir()
    (outside / "f").write_text("x")
    outside.chmod(0o555)
    (ro / "link").symlink_to(outside)                  # never followed
    shared = tmp_path / "shared-object"                 # a hard link's mode is shared
    shared.write_text("x")
    shared.chmod(0o444)
    os.link(shared, ro / "object")
    locked = d / "a-1" / "tmp" / "locked"                # 0400: rm cannot even enter it
    locked.mkdir()
    (locked / "f").write_text("x")
    locked.chmod(0o400)
    ro.chmod(0o555)
    try:
        assert gc.remove(d) and not d.exists()
        assert outside.stat().st_mode & 0o777 == 0o555
        assert shared.stat().st_mode & 0o777 == 0o444    # nothing outside data changed
    finally:
        outside.chmod(0o755)
