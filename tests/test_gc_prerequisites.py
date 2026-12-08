"""Previously installed GC lease, retention and heartbeat contracts."""
import json
from pathlib import Path
import pytest
from conftest import one_step
from test_driver import GOOD

def test_a_cancelled_batchs_diag_worktrees_go_at_the_next_pass_unless_a_run_is_live(ilk):
    # the diagnostic-cache incident, Oct 25: diag worktrees of cancelled batches stayed 7 days (only ship
    # removed them) and piled up as "Detached HEAD" entries in Orca. They are probe caches.
    from ilk2 import batches, clock, gitops, paths, supervisor
    ilk.make_repo()
    ilk.project()
    bid = ilk.submit(one_step())
    head = ilk.git(ilk.repo, "rev-parse", "HEAD")
    diag = gitops.add_worktree(ilk.repo, paths.diag(bid) / head[:12], head)
    (diag / ".ilk2-setup-done").write_text("1\n")             # untracked: needs --force
    rid = ilk.new_run(bid)
    batches.cancel(ilk.s, bid, "human")
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    sp.gc_worktrees()
    assert diag.exists()                                         # a live run may still probe
    ilk.s.update("runs", rid, {"status": "ended", "ended_at": clock.wall()}, actor="t", reason="t")
    assert sp.gc_worktrees() == [bid]
    assert not paths.diag(bid).exists()
    assert str(diag) not in ilk.git(ilk.repo, "worktree", "list")


def test_a_finished_worktree_stays_while_its_delivery_is_open(ilk):
    # delivery.listing hands execution_root to the deliverer (docs/10), so it must exist.
    from ilk2 import supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    ilk.s.insert("deliveries", {"id": bid, "kind": "pr", "base": "main", "draft": 0,
                                "deliverer": "x", "status": "claimed", "updated_at": 0})
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (sp.b.worktrees_keep + 60, bid))
    sp.gc_worktrees()
    assert root.exists()                                         # claimed: the deliverer may use it
    with ilk.s.tx() as c:
        c.execute("UPDATE deliveries SET status = 'failed' WHERE id = ?", (bid,))
    sp.gc_worktrees()
    assert root.exists()                                         # failed can be retried (Codex review)
    with ilk.s.tx() as c:
        c.execute("UPDATE deliveries SET status = 'done' WHERE id = ?", (bid,))
    assert sp.gc_worktrees() == [bid] and not root.exists()


def test_a_finished_worktree_stays_while_a_consumer_holds_its_root_lease(ilk):
    # Codex review, Oct 25: a consumer can hold a finished batch's root independently of a
    # delivery (lease.consumer_acquire); removing it would break the consumer's recovery.
    from ilk2 import supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = ilk.s.get("batches", bid)["execution_root"]
    with ilk.s.tx() as c:
        c.execute("UPDATE root_leases SET holder = 'consumer-expired', owner = 'x' WHERE root = ?",
                  (root,))
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (bounds_keep() + 60, bid))
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    sp.gc_worktrees()
    assert Path(root).exists()                                   # fenced, not released: kept
    with ilk.s.tx() as c:
        c.execute("UPDATE root_leases SET holder = 'released' WHERE root = ?", (root,))
    assert sp.gc_worktrees() == [bid] and not Path(root).exists()


def test_gc_claims_the_root_lease_before_removing_so_a_racing_acquire_fails(ilk, monkeypatch):
    # Codex re-review, Oct 25: gc read `released`, then removed outside that transaction, so a
    # consumer acquiring in between got a root that gc deleted right after.
    import pytest
    from ilk2 import gitops, lease, supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = ilk.s.get("batches", bid)["execution_root"]
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (bounds_keep() + 60, bid))
    real, raced = gitops.remove_worktree, []

    def remove(repo, path):                                      # a consumer acquires mid-removal
        row = lease.get(ilk.s, root)
        with pytest.raises(lease.Conflict):
            lease.consumer_acquire(ilk.s, root, row["generation"], row["accepted_head"], "x",
                                   row["accepted_head"], 600)
        raced.append(row["holder"])
        real(repo, path)
        return Finished()
    monkeypatch.setattr(gitops, "start_remove_worktree", remove)
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    assert sp.gc_worktrees() == [bid] and not Path(root).exists()
    assert raced == ["reclaimed"] and lease.get(ilk.s, root)["holder"] == "reclaimed"


def test_a_root_that_survives_removal_is_released_again(ilk, monkeypatch):
    from ilk2 import gitops, lease, supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = ilk.s.get("batches", bid)["execution_root"]
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (bounds_keep() + 60, bid))
    monkeypatch.setattr(gitops, "start_remove_worktree", lambda repo, path: Finished())   # fails
    supervisor.Supervisor(ilk.s, load_check=False).gc_worktrees()
    assert Path(root).exists() and lease.get(ilk.s, root)["holder"] == "released"


def test_a_claim_left_by_a_crash_is_finished_on_the_next_pass(ilk):
    # Codex re-review, Oct 25: a crash after gc_claim left `reclaimed` with the root still on
    # disk, and every later pass skipped it.
    from ilk2 import lease, supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = ilk.s.get("batches", bid)["execution_root"]
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (bounds_keep() + 60, bid))
    assert lease.gc_claim(ilk.s, root)                           # the crashed pass's claim
    assert Path(root).exists()
    assert supervisor.Supervisor(ilk.s, load_check=False).gc_worktrees() == [bid]
    assert not Path(root).exists()


def test_an_exception_during_removal_gives_the_root_back(ilk, monkeypatch):
    import pytest
    from ilk2 import gitops, lease, supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = ilk.s.get("batches", bid)["execution_root"]
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (bounds_keep() + 60, bid))

    def boom(repo, path):
        raise OSError("disk")
    monkeypatch.setattr(gitops, "start_remove_worktree", boom)
    with pytest.raises(OSError):
        supervisor.Supervisor(ilk.s, load_check=False).gc_worktrees()
    assert lease.get(ilk.s, root)["holder"] == "released"


def bounds_keep() -> float:
    from ilk2 import bounds
    return bounds.Bounds().worktrees_keep


def test_finished_worktrees_are_kept_seven_days():
    # Oct 25: 1 day removed 36 roots gh-resolve's reap still reads (`git -C <execution_root>
    # rev-parse <branch>`, gh-resolve reap.py); back to 7 days. Diag worktrees still go at once.
    from ilk2 import bounds
    assert bounds.Bounds().worktrees_keep == 7 * 24 * 60 * 60


def test_a_gc_pass_stops_at_its_time_budget_and_the_next_pass_continues(ilk, monkeypatch):
    # Oct 25: one pass removing many large worktrees kept the supervisor from ticking for 3+ min
    # (bound 180 s), so health would have restarted it mid-removal.
    from ilk2 import gitops, supervisor
    ilk.make_repo()
    ilk.project()
    bids = []
    for _ in range(3):
        ilk.script([GOOD])
        bid = ilk.submit(one_step())
        assert ilk.drive_inprocess(bid) == "shipped"
        bids.append(bid)
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches'", (bounds_keep() + 60,))
    real = gitops.remove_worktree

    # Virtual seconds preserve the 4:3 budget/removal ratio without making real
    # Git inventory compete for a fragile 100 ms wall-clock margin. The real
    # deadline/child termination contract is covered in test_gc_deadline.py.
    # registrations() also passes remaining virtual seconds to real Git as a
    # subprocess timeout: keep these values large enough for 10-40s of real I/O.
    now = [0.0]
    monkeypatch.setattr(supervisor.clock, "mono", lambda: now[0])

    def slow(repo, path):
        now[0] += 30.0
        real(repo, path)
        return Finished()
    monkeypatch.setattr(gitops, "start_remove_worktree", slow)
    monkeypatch.setattr(supervisor, "GC_PASS_BUDGET", 40.0)
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    first = sp.gc_worktrees()
    assert 1 <= len(first) < 3
    done = set(first)
    while len(done) < 3:
        more = sp.gc_worktrees()
        assert more
        done |= set(more)


class Finished:
    """What a removal double returns once it ran synchronously: a child that is already over
    (poll() 0), so the pass neither waits for it nor re-stamps its tick."""

    pid = None

    def poll(self):
        return 0


def sleeper(seconds: float = 120):
    """A removal that has done nothing yet: a real child, two minutes long, in its own session."""
    import subprocess
    import sys
    return subprocess.Popen([sys.executable, "-c", f"import time; time.sleep({seconds})"],
                            start_new_session=True, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def shipped_past_its_keep_window(ilk):
    """A shipped batch whose 7-day window is over, so the next pass has its root to remove
    (its diag dir went at the first pass, inside the window). Its runs' own tmp dirs go with
    the root at that pass and would report the batch too, so they are cleared here: the root
    is then the pass's only work, as it was on rezmac (Dec 8)."""
    import shutil
    from ilk2 import paths, supervisor
    ilk.make_repo()
    ilk.project()
    ilk.script([GOOD])
    bid = ilk.submit(one_step())
    assert ilk.drive_inprocess(bid) == "shipped"
    root = Path(ilk.s.get("batches", bid)["execution_root"])
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    sp.gc_worktrees()
    assert root.exists()
    for r in ilk.s.all("SELECT id FROM runs WHERE batch_id = ?", bid):
        for tmp in paths.run_dir(r["id"]).glob("a-*/tmp"):
            shutil.rmtree(tmp)
    with ilk.s.tx() as c:
        c.execute("UPDATE transitions SET at = at - ? WHERE entity = 'batches' AND entity_id = ?",
                  (sp.b.worktrees_keep + 60, bid))
    return sp, bid, root


def test_a_slow_worktree_removal_keeps_the_supervisors_tick_alive(ilk, monkeypatch):
    # rezmac, Dec 8: the hourly pass spent 184 s in one worktree removal with the stamp its
    # tick had written at the start, the health job read that as a hung supervisor and
    # kickstarted it, and its restart ended three live runs `lost`. To the health job a
    # working supervisor and a hung one differ only by that stamp.
    import os
    from ilk2 import clock, gitops, health, procs, supervisor
    sp, bid, root = shipped_past_its_keep_window(ilk)
    now_w, now_m = clock.wall(), clock.mono()
    with ilk.s.tx() as c:  # this process, a supervisor started an hour ago, last tick 400 s ago
        c.execute("UPDATE supervisor SET pid = ?, proc_start = ?, boot_time = ?, started_wall = ?, "
                  "tick_wall = ?, tick_mono = ? WHERE id = 1",
                  (os.getpid(), procs.start_time(os.getpid()), clock.boot_time(), now_w - 3600,
                   now_w - 400, now_m - 400))
    # before anything may be judged stale: a verdict is recorded, never run
    monkeypatch.setenv("ILK2_KICKSTART_CMD", json.dumps(["/usr/bin/true"]))
    stale = health.check(ilk.s, sp.b)["stale"]      # stale as set, by the stale bound
    assert stale is not None and 400 <= int(stale.split()[2][:-1]) < 420, stale
    children = []

    def start(repo, path):                                   # git, two minutes long
        children.append(sleeper())
        return children[-1]
    monkeypatch.setattr(gitops, "start_remove_worktree", start)
    monkeypatch.setattr(supervisor, "GC_REMOVE_CAP", 1.0)
    monkeypatch.setattr(supervisor, "GC_HEARTBEAT_S", 0.05)
    verdicts, beat = [], sp.heartbeat

    def heartbeat():                    # the health job, each time the supervisor re-stamps
        beat()
        verdicts.append(health.check(ilk.s, sp.b)["stale"])
    monkeypatch.setattr(sp, "heartbeat", heartbeat)
    try:
        assert sp.gc_worktrees() == []                       # the child only slept: nothing removed
        assert root.exists()
        assert len(verdicts) >= 3 and verdicts == [None] * len(verdicts)  # neither stale nor gone
        assert clock.mono() - ilk.s.one("SELECT tick_mono FROM supervisor WHERE id = 1")["tick_mono"] < 1
    finally:
        for p in children:
            if p.poll() is None:
                p.kill()
            p.wait()


def test_a_worktree_removal_that_outlives_its_cap_is_stopped_and_the_next_pass_resumes_it(ilk,
                                                                                         monkeypatch):
    import time
    from ilk2 import gitops, lease, supervisor
    sp, bid, root = shipped_past_its_keep_window(ilk)
    children = []

    def start(repo, path):                                   # git, two minutes long
        children.append(sleeper())
        return children[-1]
    monkeypatch.setattr(gitops, "start_remove_worktree", start)
    monkeypatch.setattr(supervisor, "GC_REMOVE_CAP", 0.5)
    monkeypatch.setattr(supervisor, "GC_HEARTBEAT_S", 0.05)
    try:
        began = time.monotonic()
        assert sp.gc_worktrees() == []
        assert time.monotonic() - began < 10
        assert children[0].poll() is not None                 # stopped, not left running
        assert root.exists()
        # given back after the claim, not left `reclaimed` (a claim and its unclaim each bump
        # the generation, so the holder is what is compared)
        assert lease.get(ilk.s, str(root))["holder"] == "released"
        sp.gc_worktrees()                                    # the next pass resumes it
        assert len(children) == 2
    finally:
        for p in children:
            if p.poll() is None:
                p.kill()
            p.wait()


def test_a_runs_tmp_dirs_are_removed_by_the_same_capped_child(ilk, monkeypatch):
    # The other half of the Dec 8 pass: a run's tmp dir went by rmtree in the supervisor's own
    # process, uncapped. The largest of the 824 on rezmac is 1.6 GB.
    from ilk2 import paths, supervisor
    sp, bid, root = shipped_past_its_keep_window(ilk)
    rid = ilk.s.one("SELECT id FROM runs WHERE batch_id = ?", bid)["id"]
    tmp = paths.run_dir(rid) / "a-test" / "tmp"
    tmp.mkdir(parents=True)
    (tmp / "f").write_text("x")
    calls, real = [], supervisor.start_remove_dir

    def start_remove_dir(path):
        calls.append(path)
        return real(path)
    monkeypatch.setattr(supervisor, "start_remove_dir", start_remove_dir)
    assert sp.gc_worktrees() == [bid]
    assert len(calls) >= 1 and not tmp.exists()


def test_a_cancelled_batchs_diag_dir_goes_by_the_same_capped_child(ilk, monkeypatch):
    # A diagnostic worktree's removal that is stopped at the cap leaves its remains in the
    # batch's diag dir, so that dir is not rmtree'd in the supervisor's own process afterwards.
    from ilk2 import batches, clock, gitops, paths, supervisor
    ilk.make_repo()
    ilk.project()
    bid = ilk.submit(one_step())
    head = ilk.git(ilk.repo, "rev-parse", "HEAD")
    diag_wt = gitops.add_worktree(ilk.repo, paths.diag(bid) / head[:12], head)
    rid = ilk.new_run(bid)
    batches.cancel(ilk.s, bid, "human")
    ilk.s.update("runs", rid, {"status": "ended", "ended_at": clock.wall()}, actor="t", reason="t")
    calls, real = [], supervisor.start_remove_dir

    def start_remove_dir(path):
        calls.append(Path(path))
        return real(path)
    monkeypatch.setattr(supervisor, "start_remove_dir", start_remove_dir)
    sp = supervisor.Supervisor(ilk.s, load_check=False)
    assert sp.gc_worktrees() == [bid]
    assert not paths.diag(bid).exists() and not diag_wt.exists()
    assert calls == [paths.diag(bid)]


def test_a_tmp_dir_removal_refuses_a_path_outside_ilk2s_data_dir(ilk):
    # start_remove_dir is `rm -rf` on what a glob matched: nothing outside ILK2's data
    # directory reaches it.
    from ilk2 import paths, supervisor
    victim = paths.data().parent / "victim"                   # in ILK2_HOME, not under data
    victim.mkdir()
    (victim / "f").write_text("x")
    for path in (victim, paths.data(), paths.data().parent):   # data itself, and around it
        with pytest.raises(ValueError):
            supervisor.start_remove_dir(path)
    assert (victim / "f").exists()
