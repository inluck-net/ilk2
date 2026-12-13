"""`ilk2 gc`: remove what finished batches, crashes and planners left under ~/.ilk2/data
(docs/02 §2.7 "ilk2 gc"; Chad, Dec 13, 2026, after a host ran out of disk).

The supervisor's hourly pass removes a finished batch's root, its diagnostic worktrees and its
runs' temp dirs. It never removed run dirs, lane worktrees of unmerged plans, or dirs with no
row; this does. A dry run unless apply=True. Every removal is strictly inside paths.data(), and
each removed path is recorded in `gc_collected`.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import clock, lease, paths
from .store import TERMINAL, Conflict, Store

DEFAULT_OLDER_THAN = 7 * 24 * 3600  # judgment call (Chad's session, Dec 13): a week for postmortems
TEMP_PREFIXES = ("preflight-", "rsi-land-")   # tempfile dirs a crashed process left
PLANNER_DIRS = ("plan-issue", "rsi")          # planner session dirs (plan_issue.py, rsi.py)
SCHEMA = ("CREATE TABLE IF NOT EXISTS gc_collected (id INTEGER PRIMARY KEY AUTOINCREMENT, "
          "kind TEXT NOT NULL, path TEXT NOT NULL, batch_id TEXT, run_id TEXT, "
          "bytes INTEGER NOT NULL, at REAL NOT NULL)")
DONE_BATCH = tuple(sorted(TERMINAL["batches"]))


@dataclass
class Item:
    kind: str                # run, diag, worktree, orphan, planner
    path: str
    bytes: int = 0
    batch_id: str | None = None
    run_id: str | None = None
    branch: str | None = None    # worktrees: the branch whose commits decide "unpushed"
    root: bool = False           # the batch's execution root: reclaimed through its lease


@dataclass
class Kept:
    path: str
    reason: str
    detail: str = ""


@dataclass
class Plan:
    remove: list[Item] = field(default_factory=list)
    kept: list[Kept] = field(default_factory=list)

    def tally(self) -> dict:
        by: dict[str, int] = {}
        for k in self.kept:
            by[k.reason] = by.get(k.reason, 0) + 1
        kinds: dict[str, int] = {}
        for i in self.remove:
            kinds[i.kind] = kinds.get(i.kind, 0) + 1
        return {"remove": kinds, "bytes": sum(i.bytes for i in self.remove),
                "kept": len(self.kept), "kept_by_reason": by}


# -- what is on disk -------------------------------------------------------------------------

def size(p: Path) -> int:
    """Bytes on disk (du -sk; a 100 GB tree in a few seconds, no Python walk)."""
    try:
        r = subprocess.run(["du", "-sk", str(p)], capture_output=True, text=True, timeout=600)
    except subprocess.TimeoutExpired:
        return 0
    try:
        return int(r.stdout.split()[0]) * 1024
    except (IndexError, ValueError):
        return 0


def age_wall(p: Path) -> float:
    """When a dir with no row was last changed: the newest mtime of it and its children."""
    try:
        t = p.lstat().st_mtime
        for c in p.iterdir():
            try:
                t = max(t, c.lstat().st_mtime)
            except OSError:
                pass
        return t
    except OSError:
        return clock.wall()


def _children(d: Path) -> list[Path]:
    try:
        return sorted(c for c in d.iterdir() if not c.is_symlink())
    except OSError:  # missing, or not a directory
        return []


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                              timeout=120)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", "timeout")


def unpushed(wt: Path) -> int | None:
    """Commits at the worktree's HEAD that no remote-tracking ref has; None when unreadable.
    A finished root is detached at its branch's commit (docs/02 §2.7), so HEAD, not a branch."""
    r = _git(wt, "rev-list", "--count", "HEAD", "--not", "--remotes")
    try:
        return int(r.stdout.strip()) if r.returncode == 0 else None
    except ValueError:
        return None


def pr_state(repo: Path, branch: str | None, pr_url: str | None) -> str | None:
    """MERGED / CLOSED / OPEN for the branch's PR, or None (no PR, no gh, no network)."""
    target = pr_url or branch
    if not target:
        return None
    try:
        r = subprocess.run(["gh", "pr", "view", target, "--json", "state", "-q", ".state"],
                           cwd=str(repo), capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        return None
    if r.returncode != 0:
        return None
    return r.stdout.strip() or None


def _keep_unpushed(s: Store, it: Item, repo: Path | None) -> Kept | None:
    wt = Path(it.path)
    if not (wt / ".git").exists():
        return None  # not a worktree any more: nothing a remote could lack
    n = unpushed(wt)
    if n == 0:
        return None
    url = None
    if it.batch_id:
        row = s.one("SELECT pr_url FROM deliveries WHERE id = ?", it.batch_id)
        url = row["pr_url"] if row else None
    # The worktree's own branch when it has one: lane branches are named differently across
    # lineages (`<batch branch>--<slug>` or `<batch id>--<slug>`); a finished root is detached.
    r = _git(wt, "symbolic-ref", "-q", "--short", "HEAD")
    branch = r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else it.branch
    state = pr_state(repo or wt, branch, url)
    if state in ("MERGED", "CLOSED"):
        return None
    what = "unreadable" if n is None else f"{n} commit(s) on no remote"
    return Kept(it.path, "unpushed", f"{what}; PR {state or 'none'}")


# -- the plan ----------------------------------------------------------------------------------

def plan(s: Store, older_than: float = DEFAULT_OLDER_THAN, now: float | None = None,
         sizes: bool = True) -> Plan:
    now = clock.wall() if now is None else now
    cutoff = now - older_than
    out = Plan()
    data = paths.data()
    batches = {b["id"]: b for b in s.all(
        "SELECT b.*, p.repo_root, (SELECT MAX(t.at) FROM transitions t WHERE t.entity = 'batches' "
        "AND t.entity_id = b.id AND t.to_state IN ('shipped', 'cancelled')) AS ended "
        "FROM batches b JOIN projects p ON p.id = b.project_id")}
    runs = {r["id"]: r for r in s.all("SELECT id, batch_id, status, created_at, ended_at FROM runs")}
    live = {r["batch_id"] for r in runs.values() if r["status"] not in TERMINAL["runs"]}
    last_run: dict[str, float] = {}
    for r in runs.values():
        t = r["ended_at"] or r["created_at"] or 0
        last_run[r["batch_id"]] = max(last_run.get(r["batch_id"], 0), t)

    def batch_reason(bid: str) -> str | None:
        """Why a batch's dirs stay, or None when they can go."""
        b = batches.get(bid)
        if b is None:
            return "no-batch-row"
        if b["status"] not in TERMINAL["batches"]:
            return f"batch-{b['status']}"
        if bid in live:
            return "run-not-ended"
        if max(b["ended"] or now, last_run.get(bid, 0)) > cutoff:
            return "too-new"
        return None

    # runs/<run id>
    for d in _children(data / "runs"):
        r = runs.get(d.name)
        if r is None:
            if age_wall(d) < cutoff:
                out.remove.append(Item("orphan", str(d)))
            else:
                out.kept.append(Kept(str(d), "too-new", "no run row"))
            continue
        why = "run-not-ended" if r["status"] not in TERMINAL["runs"] else batch_reason(r["batch_id"])
        if why:
            out.kept.append(Kept(str(d), why))
        else:
            out.remove.append(Item("run", str(d), batch_id=r["batch_id"], run_id=r["id"]))

    # diag/<batch id>
    for d in _children(data / "diag"):
        if d.name not in batches:
            if age_wall(d) < cutoff:
                out.remove.append(Item("orphan", str(d)))
            else:
                out.kept.append(Kept(str(d), "too-new", "no batch row"))
            continue
        why = batch_reason(d.name)
        if why:
            out.kept.append(Kept(str(d), why))
        else:
            out.remove.append(Item("diag", str(d), batch_id=d.name))

    # worktrees/<batch id>[.<plan slug>]
    for d in _children(paths.worktrees()):
        bid, _, slug = d.name.partition(".")
        b = batches.get(bid)
        if b is None:
            it = Item("orphan", str(d))
            if age_wall(d) >= cutoff:
                out.kept.append(Kept(str(d), "too-new", "no batch row"))
            elif k := _keep_unpushed(s, it, None):
                out.kept.append(k)
            else:
                out.remove.append(it)
            continue
        is_root = os.path.normpath(b["execution_root"]) == os.path.normpath(str(d))
        branch = b["branch"] if not slug else f"{b['branch']}--{slug}"  # runs.lane_names
        it = Item("worktree", str(d), batch_id=bid, branch=branch, root=is_root)
        why = batch_reason(bid)
        if not why and s.one("SELECT 1 FROM deliveries WHERE id = ? AND status IN ('owed', "
                             "'claimed', 'failed')", bid):
            why = "open-delivery"
        if not why and s.one(f"SELECT 1 FROM batches WHERE execution_root = ? AND status NOT IN "
                             f"({', '.join('?' * len(DONE_BATCH))})", b["execution_root"],
                             *DONE_BATCH) and is_root:
            why = "root-shared"
        if not why and is_root:
            lr = lease.get(s, str(d))
            if lr is not None and lr["holder"] not in ("released", "reclaimed"):
                why = "root-lease"
        if why:
            out.kept.append(Kept(str(d), why))
        elif k := _keep_unpushed(s, it, Path(b["repo_root"])):
            out.kept.append(k)
        else:
            out.remove.append(it)

    # temp dirs a crash left, and planner session dirs
    for d in _children(data):
        if d.is_dir() and d.name.startswith(TEMP_PREFIXES):
            if age_wall(d) < cutoff:
                out.remove.append(Item("orphan", str(d)))
            else:
                out.kept.append(Kept(str(d), "too-new", "temp dir"))
    for name in PLANNER_DIRS:
        for d in _children(data / name):
            if age_wall(d) < cutoff:
                out.remove.append(Item("planner", str(d)))
            else:
                out.kept.append(Kept(str(d), "too-new", "planner session"))

    order = {"worktree": 0, "diag": 1, "run": 2, "planner": 3, "orphan": 4}
    out.remove.sort(key=lambda i: order.get(i.kind, 9))
    if sizes:
        for it in out.remove:
            it.bytes = size(Path(it.path))
    return out


# -- removal -----------------------------------------------------------------------------------

def _inside_data(p: Path) -> bool:
    """Strictly inside ~/.ilk2/data, at least one level below a top dir, never state.db."""
    data = Path(os.path.realpath(paths.data()))
    rp = Path(os.path.normpath(os.path.join(os.path.realpath(p.parent), p.name)))
    if rp == data or not rp.is_relative_to(data):
        return False
    rel = rp.relative_to(data).parts
    if rel[0].startswith("state.db"):
        return False
    if len(rel) == 1:
        return rel[0].startswith(TEMP_PREFIXES)
    return rel[0] in ("runs", "diag", "worktrees", *PLANNER_DIRS)


def _worktree_gitdirs(d: Path) -> set[str]:
    """The common git dirs of worktrees at or under d (2 levels): pruned after the removal."""
    found: set[str] = set()
    cands = [d] + _children(d) + [g for c in _children(d) for g in _children(c)]
    for w in cands:
        if (w / ".git").is_file():
            # no --path-format (git 2.31+): a relative answer is relative to the worktree
            r = _git(w, "rev-parse", "--git-common-dir")
            if r.returncode == 0 and r.stdout.strip():
                found.add(os.path.normpath(os.path.join(w, r.stdout.strip())))
    return found


def remove(p: Path) -> bool:
    if p.is_symlink() or not _inside_data(p):
        raise ValueError(f"refusing to remove {p}: not inside {paths.data()}")
    gitdirs = _worktree_gitdirs(p)
    for attempt in (1, 2):
        try:
            subprocess.run(["/bin/rm", "-rf", "--", str(p)], capture_output=True, timeout=1800)
        except subprocess.TimeoutExpired:
            break  # what it removed stays removed; the next pass finishes
        if not p.exists() or attempt == 2:
            break
        # Read-only dirs inside (a test's toolkit snapshot under an attempt's tmp: chad-mbp,
        # Dec 13, 2 of 902 runs) make rm fail with EACCES.
        open_dirs(p)
    for g in gitdirs:
        try:
            subprocess.run(["git", f"--git-dir={g}", "worktree", "prune"], capture_output=True,
                           timeout=120)
        except subprocess.TimeoutExpired:
            pass
    return not p.exists()


def open_dirs(root: Path) -> None:
    """u+rwx on every real directory under root, which is all rm needs. Directories only: a
    file's mode is shared by its hard links, which can live outside ~/.ilk2/data (a local git
    clone's objects, uv's cache). lstat, so a symlink is never followed (review of #32)."""
    stack = [str(root)]
    while stack:
        d = stack.pop()
        try:
            st = os.lstat(d)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        try:
            os.chmod(d, stat.S_IMODE(st.st_mode) | 0o700)
            again = os.lstat(d)
        except OSError:
            continue
        if (again.st_ino, again.st_dev) != (st.st_ino, st.st_dev) or not stat.S_ISDIR(again.st_mode):
            continue  # replaced (e.g. by a symlink) since the lstat: never walk into it
        try:
            stack.extend(os.path.join(d, e) for e in os.listdir(d))
        except OSError:
            pass


def still_removable(s: Store, it: Item) -> str | None:
    """The plan's checks again, just before removing: a pass over ~90 GB takes minutes, and a
    rework submit can reuse a finished root meanwhile (batches.submit, existing branch)."""
    if it.run_id:
        r = s.one("SELECT status FROM runs WHERE id = ?", it.run_id)
        if r and r["status"] not in TERMINAL["runs"]:
            return "run-not-ended"
    if not it.batch_id:
        return None
    b = s.one("SELECT status, execution_root FROM batches WHERE id = ?", it.batch_id)
    if b is None:
        return None
    if b["status"] not in TERMINAL["batches"]:
        return f"batch-{b['status']}"
    if s.one("SELECT 1 FROM runs WHERE batch_id = ? AND status NOT IN ('ended')", it.batch_id):
        return "run-not-ended"
    if it.kind == "worktree":
        if s.one("SELECT 1 FROM deliveries WHERE id = ? AND status IN ('owed', 'claimed', "
                 "'failed')", it.batch_id):
            return "open-delivery"
        if s.one(f"SELECT 1 FROM batches WHERE execution_root = ? AND status NOT IN "
                 f"({', '.join('?' * len(DONE_BATCH))})", it.path, *DONE_BATCH):
            return "root-shared"
    return None


def apply(s: Store, pl: Plan) -> dict:
    with s.tx() as c:
        c.execute(SCHEMA)
    done: list[Item] = []
    failed: list[dict] = []
    for it in pl.remove:
        p = Path(it.path)
        if not p.exists():
            continue
        why = still_removable(s, it)
        if why:
            pl.kept.append(Kept(it.path, why, "changed during gc"))
            continue
        claim = None
        if it.root or lease.get(s, it.path):
            claim = lease.gc_claim(s, it.path) if lease.get(s, it.path) else 0
            if claim is None:  # a consumer acquired it since the plan
                pl.kept.append(Kept(it.path, "root-lease", "acquired during gc"))
                continue
        try:
            ok = remove(p)
        except (OSError, ValueError) as e:
            ok = False
            failed.append({"path": it.path, "error": str(e)[:300]})
        if not ok:
            # As the hourly pass (supervisor._gc_root): a root whose .git is gone is partly
            # removed and stays reclaimed, never handed back to a consumer.
            if claim and (p / ".git").exists():
                try:
                    lease.gc_unclaim(s, it.path, claim)
                except Conflict:
                    pass  # the hourly pass holds or finished the same claim
            if not failed or failed[-1]["path"] != it.path:
                failed.append({"path": it.path, "error": "still present after rm"})
            continue
        done.append(it)
        with s.tx() as c:
            c.execute("INSERT INTO gc_collected (kind, path, batch_id, run_id, bytes, at) VALUES "
                      "(?, ?, ?, ?, ?, ?)", (it.kind, it.path, it.batch_id, it.run_id, it.bytes,
                                             clock.wall()))
    kinds: dict[str, int] = {}
    for it in done:
        kinds[it.kind] = kinds.get(it.kind, 0) + 1
    result = {"removed": kinds, "bytes": sum(i.bytes for i in done), "failed": failed,
              "kept": len(pl.kept), "kept_by_reason": pl.tally()["kept_by_reason"]}
    s.event("gc.pass", result)
    with s.tx() as c:
        c.execute("INSERT OR REPLACE INTO meta(key, value) VALUES ('gc-last', ?)",
                  (json.dumps({"at": clock.wall(), **result}),))
    return result


def last(s: Store) -> dict | None:
    row = s.one("SELECT value FROM meta WHERE key = 'gc-last'")
    try:
        return json.loads(row["value"]) if row else None
    except ValueError:
        return None


# -- output ------------------------------------------------------------------------------------

def gb(n: int) -> str:
    return f"{n / 1e9:.1f} GB"


def report(pl: Plan, result: dict | None, verbose: bool) -> str:
    lines = []
    by_kind: dict[str, list[Item]] = {}
    for it in pl.remove:
        by_kind.setdefault(it.kind, []).append(it)
    head = "removed" if result else "would remove"
    for kind in ("run", "diag", "worktree", "planner", "orphan"):
        items = by_kind.get(kind, [])
        if not items:
            continue
        lines.append(f"{head} {kind}: {len(items)} ({gb(sum(i.bytes for i in items))})")
        shown = items if verbose or kind in ("worktree", "orphan") else \
            sorted(items, key=lambda i: -i.bytes)[:10]
        for it in sorted(shown, key=lambda i: -i.bytes):
            lines.append(f"  {gb(it.bytes):>9}  {it.path}")
        if len(shown) < len(items):
            lines.append(f"  ... {len(items) - len(shown)} more (--verbose lists all)")
    t = pl.tally()
    by_reason = t["kept_by_reason"]
    lines.append(f"kept: {t['kept']} " + json.dumps(by_reason, sort_keys=True))
    for k in pl.kept:
        if k.reason in ("unpushed", "open-delivery", "root-lease", "root-shared") or (
                verbose and k.reason != "too-new"):
            lines.append(f"  kept: {k.reason}  {k.path}" + (f"  ({k.detail})" if k.detail else ""))
    if result:
        n_runs = result["removed"].get("run", 0)
        lines.append(f"deleted {n_runs} runs ({sum(result['removed'].values())} dirs), freed "
                     f"{gb(result['bytes'])}, kept {result['kept']} "
                     + json.dumps(result["kept_by_reason"], sort_keys=True))
        for f in result["failed"]:
            lines.append(f"  FAILED {f['path']}: {f['error']}")
    else:
        lines.append(f"dry run: would delete {t['remove'].get('run', 0)} runs "
                     f"({len(pl.remove)} dirs), {gb(t['bytes'])}; nothing deleted (--apply to delete)")
    return "\n".join(lines)


def as_json(pl: Plan, result: dict | None) -> dict:
    return {"remove": [asdict(i) for i in pl.remove], "kept": [asdict(k) for k in pl.kept],
            "tally": pl.tally(), "result": result}
