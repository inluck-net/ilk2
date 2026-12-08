"""The worker: one Claude Code session with MiMo, isolated to a worktree (docs/02 §2.6).

Dispatch goes through the CLI (Q1, decided by P1 step 2). Each attempt gets:
- a private config dir copied from the pinned template, with ilk2's hook added;
- a sandbox-exec profile that allows writes only to the worktree, a per-attempt temp dir,
  the config dir, the hook log, and Claude Code's own scratch (P1 finding 8);
- an environment without inherited provider or ilk variables;
- its own process group, terminated with every descendant group plus a cwd sweep.
Attempt outcome is one of: done, error, api, quota, crashed, timeout, cancelled.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths, procs

HOOK = Path(__file__).with_name("worker_hook.py")
SCRUB = ("ANTHROPIC_", "CLAUDE_CODE_", "CLAUDECODE", "CLAUDE_CONFIG_DIR", "ILK_", "ILK2_",
         # these override autoCompactEnabled, so the pin below would silently not hold (W2)
         "DISABLE_AUTO_COMPACT", "DISABLE_COMPACT")
GITHUB_TOKENS = {"GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN"}
# docs/06 W2: auto-compact pinned on, as a safety net only (one step is the context bound,
# docs/02 §2.6). Passed with --settings, which outranks the consumer repo's .claude/settings.json.
# Judgment call: the window (autoCompactWindow) is left to Claude Code; wrong if W4's peaks near it.
PINNED_SETTINGS = {"autoCompactEnabled": True}

API_ERROR = re.compile(r"API Error: (429|5\d\d)|overloaded|rate.?limit", re.I)
QUOTA = re.compile(r"quota|insufficient.?balance|usage limit|credit balance", re.I)
LONG_REQUEST_S = 60.0  # a "long request" (evidence E5): thinking plus one large write


def _retryable_provider_result(result: dict) -> bool:
    """Trusted terminal fields, never model/tool text, select the existing API budget.

    Issue #14: the CLI can emit subtype=success while is_error=true and the
    provider status or transport failure is only present in structured fields.
    Keep unknown/malformed fields on the legacy classification path.
    """
    if result.get("is_error") is not True:
        return False
    status = result.get("api_error_status")
    if status is not None:
        if type(status) is not int:
            return False
        if status == 429 or 500 <= status <= 599:
            return True
        if 400 <= status <= 499:
            return False
    return (result.get("api_error_type") in ("rate_limit_error", "overloaded_error")
            or result.get("api_error") == "connection_failed")


@dataclass
class WorkerConfig:
    claude_bin: str = "claude"
    # Follows ILK2_HOME, so tests never copy the real template (credentials) anywhere.
    template: Path = field(default_factory=lambda: paths.home() / "worker-template")
    max_turns: int = 400
    sandbox: bool = True
    sandbox_allow: list[str] = field(default_factory=list)
    # Directories outside the worktree the worker may also edit (plan-issue's drafts dir): both
    # the sandbox and the hook allow them. sandbox_allow alone leaves the hook refusing them.
    write_dirs: list[str] = field(default_factory=list)
    deny_commands: list[str] = field(default_factory=list)
    hook: bool = True
    hook_python: str = sys.executable
    permission_mode: str = "bypassPermissions"
    # Per project (docs/03 §3.4, the levers never built until Oct 18): the worker's model and
    # effort, passed as claude's --model / --effort. None leaves the template's choice.
    model: str | None = None
    effort: str | None = None


@dataclass
class AttemptFiles:
    root: Path

    @property
    def config(self) -> Path: return self.root / "config"
    @property
    def tmp(self) -> Path: return self.root / "tmp"
    @property
    def logs(self) -> Path: return self.root / "logs"
    @property
    def gh_config(self) -> Path: return self.tmp / "gh-config"


def tool_dirs(worktree: Path) -> list[str]:
    base = f"/private/tmp/claude-{os.getuid()}"
    keys = {re.sub(r"[^A-Za-z0-9-]", "-", str(p)) for p in (worktree, os.path.realpath(worktree))}
    return [f"{base}/{k}" for k in sorted(keys)]


def private_dirs() -> list[str]:
    """What a worker never reads: the engine's store and run dirs (project configs, other
    attempts' transcripts), the worker template, and V1's data and worker homes. gh-resolve P5
    batch, Oct 13: a worker spent 21 of 25 minutes querying state.db and reading ilk2's source to
    work out why earlier attempts were refused, instead of doing the step. V1's code releases
    (~/.ilk) stay readable: consumer tests load V1 skills through ~/.claude/skills links."""
    home = Path.home()
    dirs = [paths.data(), paths.home() / "worker-template", home / ".ilk-data"]
    dirs += sorted(home.glob(".claude-worker*")) + [home / ".claude-manager"]
    return [os.path.realpath(p) for p in dirs]


def user_temp_dir() -> str | None:
    try:
        out = subprocess.run(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], capture_output=True,
                             text=True, timeout=5).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return os.path.realpath(out) if out else None


def sandbox_profile(worktree: Path, files: AttemptFiles, extra: list[str] = (),
                    private: list[str] | None = None) -> str:
    allowed = [os.path.realpath(p) for p in (worktree, files.tmp, files.config, files.logs, *extra)]
    allowed += tool_dirs(worktree)
    # macOS mktemp ignores TMPDIR and writes to the per-user temp dir: a consumer script's bare
    # `mktemp` (kira's consistency-regression.sh) failed in V1's sandbox on the unchanged base
    # (gh-resolve-e1, Oct 14). That dir holds temp files only.
    subpaths = " ".join(f'(subpath "{p}")' for p in allowed)
    user_tmp = user_temp_dir()
    # writes only: reads there are not restricted anyway, and adding it to the read allow-list
    # would re-allow private dirs that happen to sit under it
    write_extra = f' (subpath "{user_tmp}")' if user_tmp else ""
    private = private_dirs() if private is None else private
    # Contents only (file-read-data): path lookups and stat through these dirs keep working, so
    # git and realpath on the worktree under data/worktrees are unaffected. Later rules win.
    hidden = " ".join(f'(subpath "{p}")' for p in private)
    reads = (f"(deny file-read-data {hidden})\n(allow file-read-data {subpaths})\n"
             if private else "")
    return ("(version 1)\n(allow default)\n(deny file-write*)\n"
            f'(allow file-write* {subpaths}{write_extra} (subpath "/dev")\n'
            '  (regex #"^/private/tmp/claude-[0-9a-f]+-cwd$"))\n' + reads)


def bwrap_args(worktree: Path, files: AttemptFiles, extra: list[str] = (),
               private: list[str] | None = None) -> list[str]:
    """The Linux twin of sandbox_profile (bubblewrap; fleet c, Dec 8): the same write allow-list
    and the same hidden dirs, as a mount layout instead of a Seatbelt profile.
    - The root is read-only; /dev stays writable, as the profile allows /dev.
    - /tmp is a private tmpfs. On macOS the profile allows Claude Code's scratch under
      /private/tmp and the per-user temp dir; a private /tmp gives the worker the same writes
      without letting it touch the host's /tmp.
    - Each private dir is masked by an empty tmpfs; then every allowed dir is bound writable on
      top, so a worktree inside the store stays reachable (the profile's "later rules win").
      Bind sources are host paths, so an allowed dir under /tmp is reachable too.
    Network is not restricted, as `(allow default)` leaves it on macOS.
    No --die-with-parent: sandbox-exec execs the worker, so on macOS a group TERM reaches the
    worker alone and it gets the TERM grace. With --die-with-parent, bwrap's own death on that
    TERM would SIGKILL the worker at once (test_s17). Without it, the group TERM, KILL and the
    cwd sweep treat the worker exactly as on macOS."""
    allowed = [os.path.realpath(p) for p in (worktree, files.tmp, files.config, files.logs, *extra)]
    private = private_dirs() if private is None else private
    args = ["bwrap", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--tmpfs", "/tmp"]
    for p in private:
        if os.path.isdir(p):
            args += ["--tmpfs", p]
    for p in dict.fromkeys(allowed):
        if os.path.exists(p):
            args += ["--bind", p, p]
    return args + ["--"]


def prepare(cfg: WorkerConfig, files: AttemptFiles, worktree: Path, gate_commands: list[list[str]],
            fresh_config: bool = True) -> None:
    """Create the attempt's config dir, temp dir and logs. Values are never printed."""
    for d in (files.root, files.tmp, files.logs):
        d.mkdir(parents=True, mode=0o700, exist_ok=True)
    if fresh_config and files.gh_config.exists():
        shutil.rmtree(files.gh_config)
    files.gh_config.mkdir(mode=0o700, exist_ok=True)
    if fresh_config or not (files.config / "settings.json").exists():
        files.config.mkdir(parents=True, mode=0o700, exist_ok=True)
        src = cfg.template / "settings.json"
        settings = json.loads(src.read_text()) if src.exists() else {}
        if isinstance(settings.get("env"), dict):
            settings["env"] = {k: v for k, v in settings["env"].items()
                               if k not in GITHUB_TOKENS and k != "GH_CONFIG_DIR"}
        settings.pop("hooks", None)
        if cfg.hook:
            settings["hooks"] = {"PreToolUse": [{
                "matcher": "Bash|Edit|Write|MultiEdit|NotebookEdit",
                "hooks": [{"type": "command", "command": f"{cfg.hook_python} -I {HOOK}"}]}]}
        dst = files.config / "settings.json"
        if dst.exists():
            dst.unlink()
        fd = os.open(dst, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(settings, f, indent=2)
    (files.logs / "gates.json").write_text(json.dumps(gate_commands))
    (files.logs / "write_dirs.json").write_text(json.dumps([os.path.realpath(d) for d in cfg.write_dirs]))
    (files.logs / "deny_commands.json").write_text(json.dumps(cfg.deny_commands))
    (files.logs / "sandbox.sb").write_text(sandbox_profile(worktree, files,
                                                           [*cfg.sandbox_allow, *cfg.write_dirs]))
    if sys.platform.startswith("linux"):
        (files.logs / "sandbox.bwrap.json").write_text(json.dumps(
            bwrap_args(worktree, files, [*cfg.sandbox_allow, *cfg.write_dirs])))


def worker_env(files: AttemptFiles, worktree: Path) -> dict[str, str]:
    env = {k: v for k, v in procs.host_env().items()
           if not k.startswith(SCRUB) and k not in GITHUB_TOKENS and k != "GH_CONFIG_DIR"}
    env["CLAUDE_CONFIG_DIR"] = str(files.config)
    env["GH_CONFIG_DIR"] = str(files.gh_config)
    env["TMPDIR"] = os.path.realpath(files.tmp) + "/"
    # zsh writes here-documents under $TMPPREFIX (default /tmp/zsh), not $TMPDIR: the sandbox
    # refused a planner's heredoc on Oct 19 ("can't create temp file for here document").
    env["TMPPREFIX"] = os.path.realpath(files.tmp) + "/zsh"
    env["ILK2_WORKTREE"] = os.path.realpath(worktree)
    env["ILK2_GATES_FILE"] = str(files.logs / "gates.json")
    env["ILK2_WRITE_DIRS_FILE"] = str(files.logs / "write_dirs.json")
    env["ILK2_DENY_COMMANDS_FILE"] = str(files.logs / "deny_commands.json")
    env["ILK2_HOOK_LOG"] = str(files.logs / "hook.jsonl")
    return env


@dataclass
class Dispatch:
    proc: subprocess.Popen
    log_path: Path
    worktree: Path
    t0: float
    session_id: str | None = None
    init_model: str | None = None
    result: dict | None = None
    timings: dict = field(default_factory=dict)
    tool_uses: list = field(default_factory=list)
    thinking_chars: int = 0
    thinking_s: float = 0.0
    peak_context: int = 0      # largest prompt (input + cache) of any turn: docs/02 §2.6
    compactions: int = 0       # compaction system events seen in the stream
    # Pace (kira-cloudflare-44, Oct 16: steps sized against the worker's real pace). A turn is
    # one main-loop model response (one message id, however many stream events carry it); its
    # model time runs from the last tool result (or the start) to the response's first event.
    # Counted here because a session killed at the cap emits no result with num_turns.
    turns: int = 0
    model_s: float = 0.0
    # Requests (docs/07 §7.4.1, evidence E5): a main-loop response runs from the last tool result
    # to its *last* stream event. model_s stops at the first, so it misses the writing of a large
    # tool_use block: in batch 17d single requests ran 3-8 min and one wrote 46,638 characters.
    _reqs: dict = field(default_factory=dict)       # message id -> [start, end]
    tool_s: float = 0.0
    _last_main: float | None = None
    _turn_ids: set = field(default_factory=set)
    _since_user: float = 0.0
    capped: bool = False
    cancelled: bool = False
    requested: dict = field(default_factory=dict)   # the project's --model / --effort, if any
    terminated: dict | None = None
    _last: float = 0.0

    @property
    def pgid(self) -> int:
        return self.proc.pid

    def _note(self, ev: dict, t: float) -> None:
        typ = ev.get("type")
        last, self._last = self._last, t
        if typ == "system" and ev.get("subtype") == "init":
            self.session_id = ev.get("session_id")
            self.init_model = ev.get("model")
            self.timings.setdefault("init_s", t)
        elif typ == "system" and ev.get("subtype") == "compact_boundary":
            # Agent SDK SDKCompactBoundaryMessage; pre_tokens is the context just before it
            self.compactions += 1
            pre = int((ev.get("compact_metadata") or {}).get("pre_tokens") or 0)
            self.peak_context = max(self.peak_context, pre)
        elif typ == "user":
            self._since_user = t  # a tool result: the next turn's model time starts here
            if self._last_main is not None:
                self.tool_s += max(0.0, t - self._last_main)
                self._last_main = None
        elif typ == "assistant":
            self.timings.setdefault("first_assistant_s", t)
            mid = (ev.get("message") or {}).get("id")
            if not ev.get("parent_tool_use_id") and mid and mid not in self._turn_ids:
                self._turn_ids.add(mid)
                self.turns += 1
                self.model_s += max(0.0, t - self._since_user)
            if not ev.get("parent_tool_use_id") and mid:
                self._reqs.setdefault(mid, [self._since_user, t])[1] = t
                self._last_main = t
            # main loop only: a subagent's turns (parent_tool_use_id set) have their own context
            u = {} if ev.get("parent_tool_use_id") else ((ev.get("message") or {}).get("usage") or {})
            ctx = sum(int(u.get(k) or 0) for k in ("input_tokens", "cache_read_input_tokens",
                                                     "cache_creation_input_tokens"))
            self.peak_context = max(self.peak_context, ctx)
            for b in (ev.get("message") or {}).get("content", []):
                if b.get("type") == "thinking":
                    self.thinking_chars += len(b.get("thinking", ""))
                    self.thinking_s += t - last
                elif b.get("type") == "tool_use":
                    self.tool_uses.append(b.get("name", "?"))
                    self.timings.setdefault("first_tool_use_s", t)
                    if b.get("name") in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
                        self.timings.setdefault("first_edit_s", t)
                        if not ev.get("parent_tool_use_id") and mid in self._reqs:
                            self.timings.setdefault("first_edit_start_s", self._reqs[mid][0])
        elif typ == "result":
            self.result = ev
            self.timings["result_s"] = t

    def wait(self, cap_s: float, term_grace_s: float = 30.0, kill_grace_s: float = 60.0) -> str:
        """Read events until the worker exits or the attempt cap passes. Returns the outcome.

        stdout is read on a thread and the main thread watches the process, so a descendant
        that inherited the pipe cannot hold the driver past the worker's own exit. The cap is
        on monotonic time, which does not advance while the Mac sleeps (§2.10, S16).
        """
        lock = threading.Lock()

        def read() -> None:
            assert self.proc.stdout is not None
            with self.log_path.open("a") as log, self.proc.stdout:  # the pipe closes at EOF
                for line in self.proc.stdout:
                    line = line.strip()
                    if not line:
                        continue
                    t = time.monotonic() - self.t0
                    try:
                        ev = json.loads(line)
                    except json.JSONDecodeError:
                        ev = {"type": "_unparsed", "text": line[:200]}
                    log.write(json.dumps({"t": round(t, 3), "ev": ev}) + "\n")
                    log.flush()
                    with lock:
                        self._note(ev, t)

        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = self.t0 + cap_s
        while self.proc.poll() is None:
            if time.monotonic() >= deadline:
                self.capped = True
                self.terminate(term_grace_s, kill_grace_s)
                break
            time.sleep(0.1)
        reader.join(timeout=2)
        swept = procs.sweep(self.worktree)  # also frees a pipe an orphan still holds
        if swept:
            self.timings["swept"] = len(swept)
        reader.join(timeout=2)
        self.timings["exit_s"] = time.monotonic() - self.t0
        return self.outcome()

    def terminate(self, term_grace_s: float = 30.0, kill_grace_s: float = 60.0) -> dict:
        self.terminated = procs.terminate_group(self.pgid, self.proc.poll, term_grace_s,
                                                kill_grace_s, sweep_root=self.worktree)
        return self.terminated

    def cancel(self, term_grace_s: float = 30.0, kill_grace_s: float = 60.0) -> dict:
        self.cancelled = True
        return self.terminate(term_grace_s, kill_grace_s)

    def outcome(self) -> str:
        if self.capped:
            return "timeout"
        if self.cancelled:
            return "cancelled"
        r = self.result
        if r is None:
            return "crashed"
        if r.get("is_error"):
            text = str(r.get("result", ""))
            if QUOTA.search(text):
                return "quota"
            if _retryable_provider_result(r) or API_ERROR.search(text):
                return "api"
            return "error"
        return "done"

    def requests(self) -> dict:
        lat = [b - a for a, b in self._reqs.values()]
        long = [x for x in lat if x > LONG_REQUEST_S]
        return {"n": len(lat), "s": round(sum(lat), 1), "long_n": len(long), "long_s": round(sum(long), 1),
                "longest_s": round(max(lat), 1) if lat else None}

    def summary(self) -> dict:
        r = self.result or {}
        return {
            "session_id": self.session_id, "init_model": self.init_model,
            "requested_model": self.requested.get("model"), "effort": self.requested.get("effort"),
            "outcome": self.outcome(), "returncode": self.proc.returncode,
            "num_turns": r.get("num_turns"), "duration_ms": r.get("duration_ms"),
            "duration_api_ms": r.get("duration_api_ms"),
            "model_usage": sorted((r.get("modelUsage") or {}).keys()),
            "tool_counts": {n: self.tool_uses.count(n) for n in sorted(set(self.tool_uses))},
            "thinking_chars": self.thinking_chars, "thinking_s": round(self.thinking_s, 1),
            "peak_context_tokens": self.peak_context, "compactions": self.compactions,
            "turns": self.turns, "model_s": round(self.model_s, 1),
            "requests": self.requests(), "tool_s": round(self.tool_s, 1),
            "timings": {k: round(v, 3) for k, v in self.timings.items()},
            "terminated": self.terminated,
        }


def dispatch(cfg: WorkerConfig, files: AttemptFiles, worktree: Path, prompt: str,
             resume: str | None = None) -> Dispatch:
    argv = [cfg.claude_bin, "-p", "--output-format", "stream-json", "--verbose",
            "--max-turns", str(cfg.max_turns), "--permission-mode", cfg.permission_mode,
            "--strict-mcp-config", "--settings", json.dumps(PINNED_SETTINGS)]
    if resume:
        argv += ["--resume", resume]
    if cfg.model:
        argv += ["--model", cfg.model]
    if cfg.effort:
        argv += ["--effort", cfg.effort]
    if cfg.sandbox and sys.platform.startswith("linux"):
        argv = [*json.loads((files.logs / "sandbox.bwrap.json").read_text()), *argv]
    elif cfg.sandbox:
        argv = ["/usr/bin/sandbox-exec", "-f", str(files.logs / "sandbox.sb"), *argv]
    log = files.logs / ("resume.jsonl" if resume else "start.jsonl")
    t0 = time.monotonic()
    # The child keeps its own descriptor; the driver's copy is closed explicitly, not left to the
    # garbage collector (ResourceWarning under pytest -n, Oct 14).
    with (files.logs / "stderr.txt").open("a") as err:
        proc = subprocess.Popen(argv, cwd=worktree, env=worker_env(files, worktree),
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err,
                                text=True, start_new_session=True)
    assert proc.stdin is not None
    try:
        proc.stdin.write(prompt)  # over stdin: the prompt never appears in process arguments
        proc.stdin.close()
    except BrokenPipeError:
        pass
    d = Dispatch(proc=proc, log_path=log, worktree=worktree, t0=t0)
    d.requested = {"model": cfg.model, "effort": cfg.effort}
    return d


# -- the brief (§2.6) ------------------------------------------------------------------------

BRIEF = """You are the worker in an automated build loop, in a git worktree at the base of this
step. Complete the step below, then reply with a short summary of what you changed.

Rules:
- Do not run git commit or git push. The driver commits after its gates pass.
- Run only targeted tests for the files you change. The driver runs the declared gates after
  your attempt; running a gate's whole suite yourself is refused.
- You can write only inside this worktree. Setuid programs such as `ps` cannot run here; a
  test that needs one may fail for you but pass in the driver's gate.
- Do not weaken tests to make them pass.
- The loop engine is not part of your task: its store, logs and other attempts are not
  readable from here. Everything you need about earlier attempts is in this brief.
- Keep scratch files and copies of the repository (for example a checkout of the base to
  compare against) in $TMPDIR, never inside the worktree: everything in the worktree is
  committed with your change.
- `git fetch` cannot update this repository's refs from here (the sandbox blocks it, and -q
  hides the error). Do not trust a fetch you ran; use the refs as the driver left them.

Declared gates (the driver runs these after you finish):
{gates}

## Step: {title}

{instructions}
"""

EVIDENCE = """

## The previous attempt left the gate red

{evidence}
"""


SCOPE_HARD = """
Files this step may change (anything else is refused, whatever the gate needs):
{paths}
"""

SCOPE_ADVICE = """
Files this step is expected to change: {paths}. This list is advice: change other files
when the step or its gates need it (an earlier rejection for changes outside a declared scope
no longer applies). Paths the project denies are still refused.
"""


DOCUMENTS = """
Plan documents (the MASTER and sub-plans this step refers to; a relative link such as
`./MASTER-x.md` means the file of that name here). Read them here; do not search for them:
{paths}
"""


def brief(title: str, instructions: str, gate_lines: list[str], evidence: str | None = None,
          preload: str | None = None, scope: list[str] = (), scope_enforced: bool = True,
          documents: list[str] = (), refreshed_at: str | None = None) -> str:
    b = BRIEF.format(title=title, instructions=instructions,
                     gates="\n".join(f"- `{g}`" for g in gate_lines) or "- (none)")
    if refreshed_at:
        b += (f"\nThe remote-tracking refs (origin/*) were fetched by the driver at {refreshed_at}, "
              "when this run started: compare against them, not against a fetch of your own.\n")
    if documents:
        b += DOCUMENTS.format(paths="\n".join(f"- `{p}`" for p in documents))
    if scope:
        b += (SCOPE_HARD.format(paths="\n".join(f"- `{p}`" for p in scope)) if scope_enforced
              else SCOPE_ADVICE.format(paths=", ".join(f"`{p}`" for p in scope)))
    if preload:
        b += "\n\n" + preload
    if evidence:
        b += EVIDENCE.format(evidence=evidence)
    return b


# -- preloaded context (§2.6, Q10) ------------------------------------------------------------

WHOLE_FILE_MAX_LINES = 600
WINDOW = 30
PRELOAD_CAP = 150_000
REF_PAD = 10
# Judgment call (Oct 13): identifier windows capped at 25k characters per file. On a gh-resolve
# step, windows from 3 large files filled the whole 150k preload and pushed out the gate's test
# files and the ranges the sub-plan names. Wrong if workers then re-read windows they lost.
WINDOWS_PER_FILE_CAP = 25_000
# A path, or a bare range in its own code span (`:6199-6252`), on one line, in order. A bare
# range belongs to the nearest path before it on that line (gh-resolve-65, Oct 18: plans write
# "`tools/x/reap.py` `_fn` `:6199-6252`", and those ranges preloaded nothing).
_PATH_OR_RANGE = re.compile(r"(?P<path>[\w./-]+\.\w+)(?::(?P<a>\d+)(?:-(?P<b>\d+))?)?"
                            r"|(?<![\w.)/:])`?:(?P<ba>\d+)(?:-(?P<bb>\d+))?")


def named_ranges(root: Path, instructions: str) -> dict[str, list[tuple[int, int]]]:
    """`path:start-end` and `path:line` references in a step's text, for files that exist, and a
    bare `:start-end` after a path on the same line: 0-based [a, b) spans padded by REF_PAD lines
    and merged per file."""
    out: dict[str, list[tuple[int, int]]] = {}

    def add(path: str, a: str, b: str | None) -> None:
        lo, hi = int(a), int(b or a)
        out.setdefault(path, []).append((max(0, lo - 1 - REF_PAD), hi + REF_PAD))

    for line in instructions.splitlines():
        last = None
        for m in _PATH_OR_RANGE.finditer(line):
            if m.group("path"):
                if not (root / m.group("path")).is_file():
                    continue
                last = m.group("path")
                if m.group("a"):
                    add(last, m.group("a"), m.group("b"))
            elif last:
                add(last, m.group("ba"), m.group("bb"))
    for path, spans in out.items():
        merged: list[tuple[int, int]] = []
        for a, b in sorted(spans):
            if merged and a <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], b))
            else:
                merged.append((a, b))
        out[path] = merged
    return out


def _numbered(lines: list[str], a: int, b: int) -> str:
    return "```\n" + "\n".join(f"{i + 1}: {lines[i]}" for i in range(a, min(b, len(lines)))) + "\n```\n"


def _windows(lines: list[str], idents: set[str]) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    for i, line in enumerate(lines):
        if any(x in line for x in idents):
            a, b = max(0, i - WINDOW), min(len(lines), i + WINDOW + 1)
            if spans and a <= spans[-1][1]:
                spans[-1] = (spans[-1][0], max(spans[-1][1], b))
            else:
                spans.append((a, b))
    return spans


def preload(root: Path, scope: list[str], instructions: str, gate_commands: list[list[str]],
            earlier_diff: str) -> str:
    """Context the driver assembles at no model cost: the files the step names, the gates'
    test files, and the diff of the batch's earlier accepted steps. Same rules as P1 step 4
    (whole files up to 600 lines, else windows around named identifiers; 150k characters).
    The text opens with a list of what it holds and of every path it does not hold in full,
    and one rule beside it: the list is the worker's half of docs/07 §7.4.2 rule 3 (no
    re-reading what the brief preloads)."""
    idents = {m for m in re.findall(r"`([A-Za-z_][A-Za-z0-9_.]{3,})`", instructions)}
    idents |= set(re.findall(r"\b([a-z_][a-z0-9_]{3,})\(", instructions))
    files: list[str] = []
    for s in scope:
        p = root / s
        if p.is_file():
            files.append(s)
        elif p.is_dir():
            files += [str(f.relative_to(root)) for f in sorted(p.rglob("*")) if f.is_file()
                      and f.suffix in (".py", ".ts", ".js", ".sh", ".md")][:20]
    for cmd in gate_commands:
        for a in cmd[1:]:
            if not a.startswith("-") and (root / a.split("::")[0]).is_file():
                files.append(a.split("::")[0])
    # (path, kind, text) per section, in the order they are written. kind is what that section
    # holds when it survives whole: a "whole" body, "windows" all in, "windows-cut" (the
    # per-file cap left its marker), or "ranges" (only the spans the step names).
    sections: list[tuple[str | None, str, str]] = []
    # First the ranges the step's text names (gh-resolve sub-plans name file:line ranges to
    # read; the worker otherwise reads each one in its own turn).
    ranges = named_ranges(root, instructions)
    only_ranges: dict[str, str] = {}
    for rel, spans in ranges.items():
        lines = (root / rel).read_text(errors="replace").splitlines()
        head = f"\n## {rel}: the ranges the step names ({len(lines)} lines in all)\n"
        sections.append((rel, "ranges", head + "".join(_numbered(lines, a, b) for a, b in spans)))
        only_ranges[rel] = ("only lines "
                            + ", ".join(f"{a + 1}-{min(b, len(lines))}" for a, b in spans)
                            + " are here")
    for rel in dict.fromkeys(files):
        body = (root / rel).read_text(errors="replace")
        lines = body.splitlines()
        if len(lines) <= WHOLE_FILE_MAX_LINES:
            if rel not in ranges:
                sections.append((rel, "whole", f"\n## {rel} ({len(lines)} lines)\n```\n{body}\n```\n"))
        else:
            wins, size = [], 0
            for a, b in _windows(lines, idents):
                w = _numbered(lines, a, b)
                if size + len(w) > WINDOWS_PER_FILE_CAP:
                    wins.append(f"[more windows in {rel} left out: read the file]\n")
                    break
                wins.append(w)
                size += len(w)
            if wins:
                kind = "windows-cut" if wins[-1].startswith("[more windows") else "windows"
                head = f"\n## {rel} ({len(lines)} lines; windows around names the step uses)\n"
                sections.append((rel, kind, head + "".join(wins)))
    if earlier_diff:
        sections.append((None, "diff",
                         f"\n## Changes from this batch's earlier steps\n```diff\n{earlier_diff}\n```\n"))
    # The list is derived from the text after the PRELOAD_CAP slice, never from what was meant
    # to go in: a section the slice cut must not be listed as here in full. The list is then
    # prepended, so it survives whatever the slice left (its room is not reserved against the
    # cap; it is one line per path).
    body = "".join(t for _, _, t in sections)
    kept = body[:PRELOAD_CAP]
    paths = list(dict.fromkeys([*ranges, *dict.fromkeys(files)]))
    seen: dict[str, dict] = {p: {"kinds": set(), "held": 0, "of": 0} for p in paths}
    off = 0
    for rel, kind, t in sections:
        if rel is not None:
            s = seen[rel]
            s["kinds"].add(kind)
            s["of"] += len(t)
            s["held"] += max(0, min(off + len(t), PRELOAD_CAP) - off)
        off += len(t)

    def _label(rel: str) -> str:
        s = seen[rel]
        if s["of"] and s["held"] < s["of"]:
            return "only partly here; read it" if s["held"] else "not here; read it"
        if "windows-cut" in s["kinds"]:
            return "only partly here; read it"
        if "whole" in s["kinds"] or "windows" in s["kinds"]:
            return "here in full"
        if "ranges" in s["kinds"] and s["held"]:
            return only_ranges[rel]
        return "not here; read it"  # a large file whose names matched no window

    listed = "\n".join(f"- `{rel}` — {_label(rel)}" for rel in paths)
    head = ("# Preloaded context (assembled by the driver)\n\n"
            "Listed content is this worktree's current version (the plan's line numbers are "
            "from an older commit), so a step's \"read these\" for a path listed as here in "
            "full is already done and needs no lookup. Read only what this list says is not "
            "(fully) here.\n\n" + listed + "\n")
    return head + kept + ("\n[preload truncated]\n" if len(body) > PRELOAD_CAP else "")
