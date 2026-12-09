"""A single GC removal must not consume the supervisor's health window."""
from __future__ import annotations

import json
import os
import shutil
import shlex
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from ilk2 import batches, bounds, clock, gitops, health, lease, paths, procs, supervisor
from ilk2.store import Conflict, Store


class GcDeadlineTests(unittest.TestCase):
    def test_two_slow_git_removals_share_one_gc_pass_deadline(self):
        """Intercept the git executable, whichever subprocess API GC uses."""
        bid, _ = self.cancelled()
        diag = paths.diag(bid)
        diag.mkdir()
        for name in ("one", "two"):
            self.git("worktree", "add", "--detach", diag / name, "HEAD")
        real_git = shutil.which("git")
        shim_dir = self.root / "bin"
        shim_dir.mkdir()
        shim = shim_dir / "git"
        calls = self.root / "removals.jsonl"
        pid_file = self.root / "removal.pid"
        shim.write_text(
            "#!/bin/sh\n"
            "case \" $* \" in\n"
            "  *\" worktree remove \"*)\n"
            "    printf '%s\\n' \"$$\" >> " + shlex.quote(str(calls)) + "\n"
            "    printf '%s\\n' \"$$\" > " + shlex.quote(str(pid_file)) + "\n"
            "    /bin/sleep 2;;\n"
            "esac\n"
            "exec " + shlex.quote(real_git) + " \"$@\"\n"
        )
        shim.chmod(0o700)
        sp = supervisor.Supervisor(self.s, load_check=False)
        sp.start()
        beats = []
        heartbeat = sp.heartbeat

        def observe_heartbeat():
            heartbeat()
            beats.append(self.s.one("SELECT tick_mono FROM supervisor WHERE id=1")["tick_mono"])

        # This test measures a running removal, not inventory latency. Capture
        # real inventory before timing and replace only that exact subprocess;
        # _GcPass still checks its budget and parses/caches the real porcelain.
        # The separate inventory-timeout/fairness test below stays independent.
        inventory_args = ("worktree", "list", "--porcelain", "-z")
        real_gitops = gitops.git
        inventory = real_gitops(self.repo, *inventory_args)
        seeded_hits = []

        def seeded_inventory(repo, *args, **kwargs):
            if Path(repo) == self.repo and args == inventory_args:
                seeded_hits.append(1)
                return inventory
            return real_gitops(repo, *args, **kwargs)

        started = time.monotonic()
        with patch.object(gitops, "git", seeded_inventory), \
             patch.dict(os.environ, {"PATH": str(shim_dir) + os.pathsep + os.environ["PATH"]}), \
             patch.object(supervisor, "GC_PASS_BUDGET", 0.8), \
             patch.object(supervisor, "GC_HEARTBEAT_S", 0.01), \
             patch.object(sp, "heartbeat", observe_heartbeat):
            sp.gc_worktrees()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.5, f"one 0.8s pass spent {elapsed:.3f}s in slow git")
        self.assertEqual(len(seeded_hits), 1, "the exact seeded inventory seam must be used")
        removals = calls.read_text().splitlines() if calls.exists() else []
        self.assertLessEqual(len(removals), 1, "a spent pass started another removal")
        self.assertEqual(len(removals), 1,
                         "one removal must start for this test to measure its deadline")
        self.assertTrue(beats, "a bounded removal must keep the existing heartbeat")
        self.assertEqual(beats, sorted(beats))
        with self.assertRaises(ProcessLookupError):
            os.kill(int(pid_file.read_text()), 0)

    def test_pass_timeout_keeps_claim_and_restart_resumes_it(self):
        bid, root = self.cancelled()
        self.git("worktree", "add", "--detach", root, "HEAD")
        head = self.git("rev-parse", "HEAD").strip()
        lease.init_driver(self.s, str(root), head)
        lease.driver_release(self.s, str(root), head)
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0), load_check=False)
        sp.start()
        children = []

        def slow_start(repo, path):
            child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"],
                                     start_new_session=True)
            children.append(child)
            return child

        with patch.object(supervisor, "GC_PASS_BUDGET", 0.2), \
             patch.object(supervisor, "GC_HEARTBEAT_S", 0.02), \
             patch.object(gitops, "start_remove_worktree", slow_start):
            self.assertEqual(sp.gc_worktrees(), [])
        self.assertEqual(lease.get(self.s, str(root))["holder"], "reclaimed")
        self.assertTrue(root.exists())
        self.assertTrue(children)
        self.assertTrue(all(child.poll() is not None for child in children))
        restarted = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0), load_check=False)
        self.assertEqual(restarted.gc_worktrees(), [bid])
        self.assertFalse(root.exists())
        self.assertEqual(lease.get(self.s, str(root))["holder"], "reclaimed")

    def test_slow_first_item_does_not_starve_later_items_after_restart(self):
        bid, _ = self.cancelled()
        diag = paths.diag(bid)
        diag.mkdir()
        roots = [diag / name for name in ("one", "two", "three")]
        for root in roots:
            self.git("worktree", "add", "--detach", root, "HEAD")
        slow = sorted(roots)[0]
        original = gitops.start_remove_worktree
        attempts = []
        children = []

        def sometimes_slow(repo, path):
            attempts.append(Path(path))
            if Path(path) == slow and attempts.count(slow) == 1:
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"],
                                         start_new_session=True)
                children.append(child)
                return child
            return original(repo, path)

        with patch.object(supervisor, "GC_PASS_BUDGET", 0.3), \
             patch.object(supervisor, "GC_HEARTBEAT_S", 0.02), \
             patch.object(gitops, "start_remove_worktree", sometimes_slow):
            for _ in range(4):
                # New supervisor objects model a restart without losing the cursor.
                supervisor.Supervisor(self.s, load_check=False).gc_worktrees()
                if not diag.exists():
                    break
        self.assertFalse(diag.exists(), "partial work must converge over bounded passes")
        self.assertEqual(set(attempts), set(roots))
        self.assertNotEqual(attempts[1], slow, "resume after the timed-out first item")
        self.assertTrue(all(child.poll() is not None for child in children))



    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="ilk2-gc-deadline-")
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "private-engine"
        self.env = patch.dict(os.environ, {
            "ILK2_HOME": str(self.home), "ILK2_TIME_SCALE": "1",
            "ILK2_KICKSTART_CMD": json.dumps(["/usr/bin/true"]),
        })
        self.env.start()
        paths.ensure()
        assert paths.db().resolve().is_relative_to(self.root)
        self.s = Store(paths.db())
        self.repo = self.root / "synthetic-repo"
        self.repo.mkdir()
        self.git_repo()
        batches.project_add(self.s, "fixture", self.repo, batches.ProjectConfig())
        self.old_alarm = signal.getsignal(signal.SIGALRM)
        self.old_timer = signal.getitimer(signal.ITIMER_REAL)
        self.assertEqual(self.old_timer, (0.0, 0.0))

    def tearDown(self):
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, self.old_alarm)
        self.s.close()
        self.env.stop()
        self.temp.cleanup()

    def cancelled(self, *, with_root=False, bid="b-gc-contained", project="fixture"):
        root = paths.worktrees() / bid
        self.s.insert("batches", {
            "id": bid, "project_id": project, "base_commit": "0" * 40,
            "branch": "fixture", "execution_root": str(root), "status": "queued",
            "snapshot": "{}", "originals": "{}", "created_at": clock.wall(),
        })
        self.s.transition("batches", bid, "cancelled", actor="fixture",
                          reason="stand-down", expect_from={"queued"})
        if with_root:
            root.mkdir()
            (root / "partial.txt").write_text("owned partial deletion")
            (root / "remaining.txt").write_text("owned retained content")
            lease.init_driver(self.s, str(root), "0" * 40)
            lease.driver_release(self.s, str(root), "0" * 40)
        return bid, root

    def assert_alarm_restored(self):
        self.assertEqual(signal.getitimer(signal.ITIMER_REAL), (0.0, 0.0))
        self.assertIs(signal.getsignal(signal.SIGALRM), self.old_alarm)

    def git(self, *args):
        return subprocess.run(
            ["git", "-c", "core.hooksPath=/dev/null", "-C", str(self.repo), *map(str, args)],
            capture_output=True, text=True, timeout=10, check=True,
        ).stdout

    def git_repo(self):
        self.git("init", "-q", "-b", "main")
        self.git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                 "commit", "--allow-empty", "-q", "-m", "fixture")

    def foreign_missing_registration(self):
        foreign = self.root / "foreign-worktree"
        self.git("worktree", "add", "--detach", foreign, "HEAD")
        shutil.rmtree(foreign)
        return foreign

    def test_partial_gitfile_missing_root_converges_without_pruning_foreign_roots(self):
        bid, root = self.cancelled()
        self.git_repo()
        self.git("worktree", "add", "--detach", root, "HEAD")
        (root / ".git").unlink()
        (root / "remaining.txt").write_text("a timed-out removal left this")
        head = self.git("rev-parse", "HEAD").strip()
        lease.init_driver(self.s, str(root), head)
        lease.driver_release(self.s, str(root), head)
        foreign = self.foreign_missing_registration()
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                   load_check=False)
        self.assertEqual(sp.gc_worktrees(), [bid])
        self.assertFalse(root.exists())
        self.assertEqual(lease.get(self.s, str(root))["holder"], "reclaimed")
        registrations = self.git("worktree", "list", "--porcelain", "-z")
        self.assertNotIn("worktree " + str(root) + "\0", registrations)
        self.assertIn("worktree " + str(foreign) + "\0", registrations)

    def test_resumed_intact_root_is_kept_and_released_on_ordinary_removal_failure(self):
        _bid, root = self.cancelled()
        self.git("worktree", "add", "--detach", root, "HEAD")
        head = self.git("rev-parse", "HEAD").strip()
        lease.init_driver(self.s, str(root), head)
        lease.driver_release(self.s, str(root), head)
        self.assertIsNotNone(lease.gc_claim(self.s, str(root)))

        class Finished:
            pid = None

            def poll(self):
                return 0

        with patch.object(gitops, "start_remove_worktree", return_value=Finished()):
            supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0), load_check=False).gc_worktrees()
        self.assertTrue((root / ".git").exists(), "a failed retry must preserve an intact root")
        self.assertEqual(lease.get(self.s, str(root))["holder"], "released")

    def test_unreadable_repository_does_not_prevent_same_batch_tmp_cleanup(self):
        bid, root = self.cancelled(with_root=True)
        run = "r-gc-finished"
        self.s.insert("runs", {"id": run, "batch_id": bid, "status": "ended",
                               "created_at": clock.wall(), "ended_at": clock.wall()})
        tmp = paths.run_dir(run) / "a-fixture" / "tmp"
        tmp.mkdir(parents=True)
        (tmp / "artifact").write_text("garbage")
        with self.s.tx() as c:
            c.execute("UPDATE projects SET repo_root=? WHERE id='fixture'",
                      (str(self.root / "missing-repo"),))
        supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0), load_check=False).gc_worktrees()
        self.assertFalse(tmp.exists(), "Git failure must not block independent tmp cleanup")
        self.assertTrue(root.exists(), "the unreadable repository root stays deferred")
        event = self.s.one("SELECT payload FROM events WHERE kind='worktrees.gc-deferred' "
                           "AND batch_id=? ORDER BY cursor DESC LIMIT 1", bid)
        self.assertEqual(json.loads(event["payload"])["reason"], "worktree-list")

    def test_partial_diag_registration_cleanup_is_targeted(self):
        bid, _ = self.cancelled()
        self.git_repo()
        diag = paths.diag(bid)
        diag.mkdir()
        worktree = diag / "old-measurement"
        self.git("worktree", "add", "--detach", worktree, "HEAD")
        (worktree / ".git").unlink()
        (worktree / "remaining.txt").write_text("partial diag")
        foreign = self.foreign_missing_registration()
        sp = supervisor.Supervisor(self.s, load_check=False)
        self.assertEqual(sp.gc_worktrees(), [bid])
        self.assertFalse(diag.exists())
        registrations = self.git("worktree", "list", "--porcelain", "-z")
        self.assertNotIn("worktree " + str(worktree) + "\0", registrations)
        self.assertIn("worktree " + str(foreign) + "\0", registrations)

    def test_missing_corrupt_and_stale_cursors_do_not_skip_existing_work(self):
        values = [None, "{broken", "[]", json.dumps({"batch": "gone", "path": "/gone"})]
        for n, value in enumerate(values):
            with self.subTest(value=value):
                bid, _ = self.cancelled(bid=f"b-cursor-{n}")
                diag = paths.diag(bid)
                diag.mkdir()
                self.git("worktree", "add", "--detach", diag / "entry", "HEAD")
                with self.s.tx() as c:
                    c.execute("DELETE FROM meta WHERE key='gc-last-item'")
                    if value is not None:
                        c.execute("INSERT INTO meta(key,value) VALUES ('gc-last-item',?)", (value,))
                self.assertIn(bid, supervisor.Supervisor(self.s, load_check=False).gc_worktrees())
                self.assertFalse(diag.exists())
                event = self.s.one("SELECT payload FROM events WHERE kind='worktrees.gc-pass' "
                                   "ORDER BY cursor DESC LIMIT 1")
                self.assertGreaterEqual(json.loads(event["payload"])["elapsed_s"], 0)

    def test_timed_out_inventory_rotates_to_the_next_project_after_restart(self):
        bad_bid, _ = self.cancelled()
        unavailable = self.root / "unavailable-repo"
        with self.s.tx() as c:
            c.execute("UPDATE projects SET repo_root=? WHERE id='fixture'", (str(unavailable),))
        batches.project_add(self.s, "next-project", self.repo, batches.ProjectConfig())
        bid, _ = self.cancelled(bid="b-gc-next", project="next-project")
        diag = paths.diag(bid)
        diag.mkdir()
        self.git("worktree", "add", "--detach", diag / "entry", "HEAD")
        real_git = gitops.git

        def inventory_timeout(repo, *args, **kwargs):
            if Path(repo) == unavailable:
                raise subprocess.TimeoutExpired(["git", *args], kwargs.get("timeout", 1))
            return real_git(repo, *args, **kwargs)

        with patch.object(gitops, "git", inventory_timeout):
            self.assertEqual(supervisor.Supervisor(self.s, load_check=False).gc_worktrees(), [])
            restarted = supervisor.Supervisor(self.s, load_check=False)
            self.assertIn(bid, restarted.gc_worktrees())
        self.assertFalse(diag.exists())
        self.assertNotEqual(bad_bid, bid)

    def test_permanently_slow_item_does_not_prevent_later_cleanup(self):
        bid, _ = self.cancelled()
        diag = paths.diag(bid)
        diag.mkdir()
        roots = [diag / name for name in ("one", "two", "three")]
        for root in roots:
            self.git("worktree", "add", "--detach", root, "HEAD")
        slow = sorted(roots)[0]
        original = gitops.start_remove_worktree
        children = []
        transactions = []

        def slow_start(repo, path):
            transactions.append(self.s.conn.in_transaction)
            if Path(path) == slow:
                child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)"],
                                         start_new_session=True)
                children.append(child)
                return child
            return original(repo, path)

        with patch.object(supervisor, "GC_PASS_BUDGET", 0.3), \
             patch.object(supervisor, "GC_HEARTBEAT_S", 0.02), \
             patch.object(gitops, "start_remove_worktree", slow_start):
            for _ in range(3):
                supervisor.Supervisor(self.s, load_check=False).gc_worktrees()
        self.assertTrue(slow.exists())
        self.assertTrue(all(not root.exists() for root in roots if root != slow))
        self.assertTrue(transactions)
        self.assertFalse(any(transactions), "no removal waits with a Store writer transaction")
        self.assertTrue(all(child.poll() is not None for child in children))


    def test_unavailable_repository_does_not_block_the_next_project(self):
        bad_bid, _ = self.cancelled()
        with self.s.tx() as c:
            c.execute("UPDATE projects SET repo_root=? WHERE id='fixture'",
                      (str(self.root / "missing-repository"),))
        batches.project_add(self.s, "next-fixture", self.repo, batches.ProjectConfig())
        bid = "b-gc-next-project"
        self.s.insert("batches", {
            "id": bid, "project_id": "next-fixture", "base_commit": "0" * 40,
            "branch": "fixture", "execution_root": str(paths.worktrees() / bid),
            "status": "queued", "snapshot": "{}", "originals": "{}",
            "created_at": clock.wall(),
        })
        self.s.transition("batches", bid, "cancelled", actor="fixture",
                          reason="stand-down", expect_from={"queued"})
        diag = paths.diag(bid)
        diag.mkdir()
        self.git("worktree", "add", "--detach", diag / "old-measurement", "HEAD")
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                   load_check=False)
        self.assertEqual(sp.gc_worktrees(), [bid])
        self.assertFalse(diag.exists())
        self.assertNotEqual(bad_bid, bid)

    def test_registered_legacy_partial_root_without_a_lease_converges(self):
        bid, root = self.cancelled()
        self.git("worktree", "add", "--detach", root, "HEAD")
        (root / ".git").unlink()
        (root / "remaining.txt").write_text("legacy partial root")
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                   load_check=False)
        self.assertEqual(sp.gc_worktrees(), [bid])
        self.assertFalse(root.exists())
        self.assertIsNone(lease.get(self.s, str(root)))
        self.assertNotIn("worktree " + str(root) + "\0",
                         self.git("worktree", "list", "--porcelain", "-z"))

    def test_unregistered_legacy_directory_is_not_forked_or_deleted(self):
        _bid, root = self.cancelled(with_root=False)
        root.mkdir()
        (root / "unknown.txt").write_text("unproved directory")
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                   load_check=False)
        with patch.object(gitops, "remove_worktree") as remove:
            self.assertEqual(sp.gc_worktrees(), [])
        remove.assert_not_called()
        self.assertTrue((root / "unknown.txt").exists())

    def test_symlink_root_never_removes_the_foreign_worktree(self):
        _bid, root = self.cancelled()
        foreign = self.root / "foreign-live"
        self.git("worktree", "add", "--detach", foreign, "HEAD")
        (foreign / "keep.txt").write_text("foreign")
        root.symlink_to(foreign, target_is_directory=True)
        sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                   load_check=False)
        with patch.object(gitops, "remove_worktree") as remove:
            self.assertEqual(sp.gc_worktrees(), [])
        remove.assert_not_called()
        self.assertTrue((foreign / "keep.txt").exists())
        self.assertIn("worktree " + str(foreign) + "\0",
                      self.git("worktree", "list", "--porcelain", "-z"))

    def test_home_alias_still_finds_the_missing_root_registration(self):
        alias = self.root / "home-alias"
        alias.symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, {"ILK2_HOME": str(alias)}):
            bid, root = self.cancelled()
            self.git("worktree", "add", "--detach", root, "HEAD")
            head = self.git("rev-parse", "HEAD").strip()
            lease.init_driver(self.s, str(root), head)
            lease.driver_release(self.s, str(root), head)
            lease.gc_claim(self.s, str(root))
            shutil.rmtree(root)
            sp = supervisor.Supervisor(self.s, bounds.Bounds(worktrees_keep=0),
                                       load_check=False)
            self.assertEqual(sp.gc_worktrees(), [bid])
            self.assertNotIn("worktree " + str(root.resolve()) + "\0",
                             self.git("worktree", "list", "--porcelain", "-z"))

    def test_home_alias_still_clears_an_absent_diag_registration(self):
        alias = self.root / "home-alias"
        alias.symlink_to(self.home, target_is_directory=True)
        with patch.dict(os.environ, {"ILK2_HOME": str(alias)}):
            bid, _ = self.cancelled()
            diag = paths.diag(bid)
            diag.mkdir()
            worktree = diag / "old-measurement"
            self.git("worktree", "add", "--detach", worktree, "HEAD")
            canonical = worktree.resolve()
            foreign = self.foreign_missing_registration()
            shutil.rmtree(diag)
            sp = supervisor.Supervisor(self.s, load_check=False)
            self.assertEqual(sp.gc_worktrees(), [bid])
            registrations = self.git("worktree", "list", "--porcelain", "-z")
            self.assertNotIn("worktree " + str(canonical) + "\0", registrations)
            self.assertIn("worktree " + str(foreign) + "\0", registrations)
