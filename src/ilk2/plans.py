"""Batch specifications: ilk2 JSON, V1 Markdown import, and the submit checks (docs/02 §2.11.2, Q2).

A batch is plans of steps. Each step declares its gates. The normalized spec is snapshotted
in the store at submission and never edited afterwards (Q3); amendments are journalled.

ilk2 JSON shape:
{
  "plans": [{"slug": "a", "depends_on": [], "verification": false,
             "steps": [{"title": "...", "instructions": "...", "scope": ["src/"],
                        "gates": [{"name": "unit", "adapter": "pytest",
                                   "command": ["python3", "-m", "pytest", "tests/x.py"],
                                   "cwd": ".", "cap_s": 600, "declares_tests": true}],
                        "expect_red": ["tests/x.py::test_new"]}]}]
}
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

SPEC_VERSION = 1   # bump when a reader of stored snapshots would read them differently
ADAPTERS = {"pytest", "vitest", "shell", "script"}  # "script": a package script not yet resolved
TEST_ADAPTERS = {"pytest", "vitest"}
DEFAULT_GATE_CAP_S = 600


class SpecError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass
class Gate:
    name: str
    adapter: str
    command: list[str]
    cwd: str = "."
    cap_s: int = DEFAULT_GATE_CAP_S
    declares_tests: bool = True
    script: str | None = None          # package script name the command was resolved from
    script_entry: str | None = None    # its package.json entry: the only part of it hashed
    env: dict[str, str] = field(default_factory=dict)  # the script's leading VAR=value (e.g. TZ=UTC)
    # Imported from a V1 local_checks entry: an exit-code check unless it resolves to a test
    # runner (V1 semantics; gh-resolve's kira plans gate on `bun run typecheck:convex`, Oct 14).
    from_v1: bool = False
    # From a V1 sub-plan's frontmatter local_checks: applied to every step, so a regression
    # check, not a step's acceptance check. A shell one red at the base is judged against the
    # base (gh-resolve #8644, Chad's go Oct 16); a step's own shell checks stay absolute (B5).
    plan_wide: bool = False


@dataclass
class Step:
    title: str
    instructions: str
    gates: list[Gate]
    scope: list[str] = field(default_factory=list)
    expect_red: list[str] = field(default_factory=list)
    # Tests that must pass after this step even if they failed at the batch base. Without it a
    # base-red test that stays red is not a new failure, so "make X pass" was inexpressible
    # (found in P2; docs/06).
    must_pass: list[str] = field(default_factory=list)


@dataclass
class Plan:
    slug: str
    steps: list[Step]
    depends_on: list[str] = field(default_factory=list)
    verification: bool = False
    # What the importer could not read faithfully; check() refuses the batch on any (docs/07 §7.4.1)
    problems: list[str] = field(default_factory=list)


@dataclass
class BatchSpec:
    plans: list[Plan]
    # The planner's documents the steps refer to (V1: the MASTER and its sub-plans), by name.
    # The driver gives each attempt a readable copy; workers cannot read the planner's dirs.
    documents: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    # Which reader built the spec: "json", or "v1-markdown" (docs/07 §7.4.1, D8). Recorded with
    # SPEC_VERSION in the snapshot, so a later reader knows what it is looking at.
    source: str = "json"

    def to_dict(self) -> dict:
        d = asdict(self)
        d["spec_version"] = SPEC_VERSION
        d.pop("problems")
        for p in d["plans"]:
            p.pop("problems", None)
        return d


def adapter_for(command: list[str]) -> str:
    """Resolve an adapter from a command. Package scripts are resolved by gates.resolve()."""
    joined = " ".join(command)
    if command and Path(command[0]).name in ("npm", "bun", "pnpm", "yarn"):
        return "script"
    if re.search(r"(^|[\s/])pytest(\s|$)|-m\s+pytest", joined):
        return "pytest"
    if re.search(r"(^|[\s/])vitest(\s|$)", joined):
        return "vitest"
    return "shell"


def _gate(d: dict, i: int) -> Gate:
    cmd = d["command"]
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    cmd, env = list(cmd), dict(d.get("env") or {})
    # A leading VAR=value is the gate's environment, not argv[0], in JSON plans as in V1
    # markdown (gh-resolve renders `TZ=UTC bun …`; Oct 14 it would have run `TZ=UTC` as a command)
    while cmd and _ASSIGN.match(cmd[0]):
        k, v = cmd.pop(0).split("=", 1)
        env.setdefault(k, v)
    return Gate(name=d.get("name") or f"gate-{i + 1}", adapter=d.get("adapter") or adapter_for(cmd),
                command=list(cmd), cwd=d.get("cwd", "."),
                cap_s=int(d.get("cap_s", DEFAULT_GATE_CAP_S)),
                declares_tests=bool(d.get("declares_tests", True)),
                script=d.get("script"), script_entry=d.get("script_entry"),
                env=env)


def from_dict(d: dict) -> BatchSpec:
    plans = []
    for p in d["plans"]:
        steps = [Step(title=s.get("title", f"step {j}"), instructions=s["instructions"],
                      gates=[_gate(g, i) for i, g in enumerate(s.get("gates", []))],
                      scope=list(s.get("scope", [])), expect_red=list(s.get("expect_red", [])),
                      must_pass=list(s.get("must_pass", [])))
                 for j, s in enumerate(p["steps"])]
        plans.append(Plan(slug=p["slug"], steps=steps, depends_on=list(p.get("depends_on", [])),
                          verification=bool(p.get("verification", False))))
    return BatchSpec(plans=plans, documents=dict(d.get("documents") or {}))


def load_json(path: Path) -> BatchSpec:
    return from_dict(json.loads(path.read_text()))


# -- V1 Markdown import -------------------------------------------------------------------

_FRONT = re.compile(r"\A---\n(.*?)\n---\n", re.S)
# '### Step N — title', or a bare '### Step N' (gh-resolve's live render, Oct 14; V1 accepts it).
_STEP = re.compile(r"(?m)^### Step (\d+)(?:[ \t]*[—:-]+[ \t]*(.*?))?[ \t]*$")
_ASSIGN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
# A step declares local_checks: a YAML key line, or a key inside another fence (json)
_DECLARES_CHECKS = re.compile(r"""(?m)^\s*local_checks:\s*$|"local_checks"\s*:""")
# A Write/Edit bullet names files a step writes (V1 safety_kernel.check_plan_admission's reader)
_WRITE_BULLET = re.compile(r"^\s*(?:[-*]|\d+[.)])\s+(?:\*\*)?(?:Write|Edit)\b", re.I)
# A sub-plan file name in a V1 registry row (V1 plan_preflight._SUBPLAN_FILENAME_RE)
_SUBPLAN_FILE = re.compile(r"(20\d{2}-\d{2}-\d{2}[a-z]?-[a-z0-9][a-z0-9-]*\.md)")
_LINK = re.compile(r"\]\(\./?([^)\s]+\.md)\)")
# V1's runtime reader (ilk-loop plan_slug.SUBPLAN_REF_RE): a dated file name after start of line,
# whitespace, a bracket, a parenthesis or a table bar, not inside a subdirectory
_V1_REF = re.compile(r"(?:^|(?<=[\s(\[|]))(?:\./)?(\d{4}-\d{2}-\d{2}[a-z]?-[a-z0-9][a-z0-9-]*\.md)", re.M)


def subplan_names(master_text: str) -> list[str]:
    """The sub-plans a MASTER names, in order of first appearance: every reference V1's runtime
    reads, plus Markdown links. Links alone missed the sub-plans of 45 of 422 V1 masters that
    name them only in their registry table (cross-parser sweep, Oct 17)."""
    found = sorted([(m.start(1), m.group(1)) for m in _V1_REF.finditer(master_text)] +
                   [(m.start(1), m.group(1)) for m in _LINK.finditer(master_text)])
    return [n for n in dict.fromkeys(n for _, n in found) if not n.startswith("MASTER-")]


def write_bullets(text: str) -> list[str]:
    """Paths a step's Write/Edit bullets name (backticked)."""
    return [p for line in text.splitlines() if _WRITE_BULLET.match(line)
            for p in re.findall(r"`([^`]+)`", line)]


def _frontmatter(text: str) -> dict:
    m = _FRONT.match(text)
    out: dict = {}
    if not m:
        return out
    key = None
    for line in m.group(1).splitlines():
        item = re.match(r"^\s+-\s+(.*)$", line)
        if item and key is not None:  # YAML block list under the previous `key:`
            if not isinstance(out.get(key), list):
                out[key] = []
            out[key].append(item.group(1).strip().strip("\"'"))
            continue
        if ":" not in line or line.startswith(" "):
            continue
        k, v = line.split(":", 1)
        key = k.strip()
        v = v.strip()
        if v.startswith(("[", "{")):
            try:
                out[k.strip()] = json.loads(v)
                continue
            except json.JSONDecodeError:
                pass
        out[k.strip()] = v
    return out


V1_CHECK_FIELDS = ("command", "cwd", "timeout")
# A YAML list item that opens with a key, and the deeper-indented `key:` lines that continue it
# A key: plain, or quoted / spaced before the colon (read so it can be refused, never skipped)
_KEY = r"""(?:"([A-Za-z_][\w-]*)"|'([A-Za-z_][\w-]*)'|([A-Za-z_][\w-]*))([ \t]*):"""
_BLOCK_SCALAR = re.compile(r"^[ \t]*[|>][+-]?[0-9]?[+-]?[ \t]*(?:#.*)?$")
_ITEM = re.compile(rf"^([ \t]*)-[ \t]*{_KEY}(.*)$")
_FIELD = re.compile(rf"^([ \t]*){_KEY}(.*)$")
_SCALAR = re.compile(r"""[ \t]*(?:"((?:[^"\\]|\\.)*)"|'((?:[^']|'')*)'|([^\n]*?))[ \t]*$""")


def _scalar(raw: str, comments: bool = True) -> str:
    """A YAML scalar: double-quoted, single-quoted or plain (to the end of the line); gh-resolve's
    plans use all three. A quoted scalar that does not close at the end of the line is read as
    plain, as before (the bad-quoting case). A plain one loses a trailing ` # comment` unless
    comments is False: a command keeps its text as it always has."""
    m = _SCALAR.fullmatch(raw)
    dq, sq, plain = m.groups() if m else (None, None, raw)
    if dq is not None:
        return dq.replace('\\"', '"').replace("\\\\", "\\")
    if sq is not None:
        return sq.replace("''", "'")
    plain = (plain or "").strip()
    return re.split(r"[ \t]#", plain, maxsplit=1)[0].strip() if comments else plain


def safe_cwd(cwd: str) -> tuple[str | None, str | None]:
    """(normalised cwd, None), or (None, why not) for a cwd that may leave the repository:
    absolute, home-relative, a `..` part, a backslash, or empty. Symlinks are checked against
    the batch base at submit (batches.cwd_problems)."""
    if not cwd or not cwd.strip():
        return None, "is empty"
    if cwd.startswith(("/", "~")):
        return None, "is not repository-relative"
    if "\\" in cwd or "\0" in cwd:
        return None, "contains a backslash or NUL"
    if ".." in cwd.split("/"):
        return None, "has a '..' part"
    return posixpath.normpath(cwd), None


def _keycol(m: re.Match) -> int:
    """The column an _ITEM/_FIELD match's key starts at."""
    return next(m.start(g) for g in (2, 3, 4) if m.group(g) is not None)


def _key(m: re.Match) -> tuple[str, bool]:
    """(key, written plainly) of an _ITEM/_FIELD match."""
    dq, sq, plain, space = m.group(2), m.group(3), m.group(4), m.group(5)
    return (dq or sq or plain), bool(plain) and not space


def _items(block: str) -> tuple[list[tuple[int, list[tuple[str, bool, str]]]], list[tuple[int, str]]]:
    """Key-opening list items of a block, [(line, [(key, plain, raw value), ...])], and the
    check-field lines that belong to no item, [(line, key)]. A blank or comment line inside an
    item is skipped; a field line indented deeper than the item's dash continues it; any other
    line ends it. A check field at the dash's indent or shallower is not the item's: YAML would
    not read it as one, and silently dropping it ran the check at the root with 600 s."""
    lines = block.splitlines()
    items, orphans, i = [], [], 0
    while i < len(lines):
        m = _ITEM.match(lines[i])
        if not m:
            f = _FIELD.match(lines[i])
            if f and _key(f)[0] in V1_CHECK_FIELDS:
                orphans.append((i + 1, _key(f)[0]))
            i += 1
            continue
        indent, start = len(m.group(1).expandtabs()), i
        fields = [(*_key(m), m.group(6))]
        # A block scalar's (`|`, `>-`) content is every deeper line after its key: skipped
        # here, so a field after it stays the item's; _block_gates refuses the command.
        content = _keycol(m) if _BLOCK_SCALAR.match(m.group(6)) else None
        i += 1
        while i < len(lines):
            ln = lines[i]
            col = len(ln) - len(ln.lstrip())
            if not ln.strip() or ln.lstrip().startswith("#") or (content is not None and col > content):
                i += 1
                continue
            f = _FIELD.match(ln)
            if not f or len(f.group(1).expandtabs()) <= indent:
                break
            fields.append((*_key(f), f.group(6)))
            content = _keycol(f) if _BLOCK_SCALAR.match(f.group(6)) else None
            i += 1
        items.append((start + 1, fields))
    return items, orphans


def _block_gates(block: str) -> tuple[list[Gate] | None, list[str]]:
    """(gates, problems) of one local_checks block. Gates is None if any command does not split
    (bad quoting). A check item reads `command`, `cwd` and `timeout` (V1_CHECK_FIELDS, in any
    order; ilk2#26); any other field, a repeated one, an unsafe cwd or a non-integer timeout is a
    problem, never dropped: an ignored `cwd:` ran a workspace member's check at the root."""
    gates, problems, unsplit = [], [], False
    items, orphans = _items(block)
    for line, k in orphans:
        problems.append(f"local_checks line {line}: field {k!r} is not indented under a check item")
    for line, fields in items:
        keys = [k for k, _, _ in fields]
        checkish = [k for k in keys if k in V1_CHECK_FIELDS]
        odd = [k for k, plain, _ in fields if not plain and (k in V1_CHECK_FIELDS or "command" in keys)]
        for k in dict.fromkeys(odd):
            problems.append(f"local_checks line {line}: field key {k!r} must be written plainly "
                            f"as `{k}:` (no quotes, no space before the colon)")
        if not checkish:
            continue  # a prose bullet, not a check
        if odd:
            continue  # reported above; not read as a check
        if "command" not in keys:
            problems.append(f"local_checks line {line}: a local check item has "
                            f"{', '.join(dict.fromkeys(checkish))} but no command")
            continue
        j = len(gates) + int(unsplit)
        where = f"local check {j + 1}"
        for k in sorted({k for k in keys if keys.count(k) > 1}):
            problems.append(f"{where}: duplicate field {k!r}")
        for k in [k for k in dict.fromkeys(keys) if k not in V1_CHECK_FIELDS]:
            problems.append(f"{where}: unsupported field {k!r} (a V1 local check reads only "
                            f"{', '.join(V1_CHECK_FIELDS)})")
        val = {k: v for k, _, v in fields}
        if _BLOCK_SCALAR.match(val["command"]):
            problems.append(f"local_checks line {line}: command is a YAML block scalar "
                            f"({val['command'].strip()}), which a V1 local check cannot carry; "
                            "write it on one line, or put the script in a file")
            continue
        c = _scalar(val["command"], comments=False)
        try:
            cmd = shlex.split(c)
        except ValueError:
            cmd = None
        env = {}
        while cmd and _ASSIGN.match(cmd[0]):  # leading VAR=value: the gate's env, not argv[0]
            k, _, v = cmd.pop(0).partition("=")
            env[k] = v
        if not cmd:
            unsplit = True
            continue
        cap = DEFAULT_GATE_CAP_S
        if "timeout" in val:
            t = _scalar(val["timeout"])
            if re.fullmatch(r"\d+", t):
                cap = int(t)
            else:
                problems.append(f"{where}: timeout {t!r} is not a whole number of seconds")
        cwd = "."
        if "cwd" in val:
            raw = _scalar(val["cwd"])
            cwd, why = safe_cwd(raw)
            if why:
                problems.append(f"{where}: cwd {raw!r} {why}")
                cwd = "."
        adapter = adapter_for(cmd)
        # A V1 local check that is not a test runner is an exit-code acceptance check
        gates.append(Gate(name=f"local-check-{j + 1}", adapter=adapter, command=cmd, cwd=cwd,
                          cap_s=cap, declares_tests=adapter != "shell", env=env, from_v1=True))
    return (None if unsplit else gates), problems


def _local_checks(sec: str) -> tuple[list[Gate], list[str]]:
    """A step's gates from its last local_checks block whose commands all parse, and the
    problems of every block. Some V1 plans keep a broken block (unescaped quotes) followed by a
    corrected copy (gh-resolve 2026-10-02f); the importer must neither crash on the first nor
    run both. A block with a field problem is reported even when a later block parses."""
    blocks = re.split(r"(?m)^\s*local_checks:\s*$", sec)[1:]
    read = [_block_gates(b.split("```")[0]) for b in blocks]
    good = [g for g, _ in read if g is not None]
    return (good[-1] if good else []), [p for _, ps in read for p in ps]


def _frontmatter_checks(text: str) -> tuple[list[Gate], list[str]]:
    """The sub-plan's own `local_checks:` in its frontmatter. In V1 they apply to every step
    that declares none of its own (gh-resolve's live plans put all gates there, Oct 14)."""
    m = _FRONT.match(text)
    if not m:
        return [], []
    fm = m.group(1)
    k = re.search(r"(?m)^local_checks:[ \t]*$", fm)
    if not k:
        return [], []
    rest = fm[k.end():]
    end = re.search(r"(?m)^\S", rest)  # the next top-level key ends the block
    gates, problems = _block_gates(rest[: end.start()] if end else rest)
    f = _FIELD.match(rest[end.start():].split("\n", 1)[0]) if end else None
    if f and _key(f)[0] in V1_CHECK_FIELDS:
        problems.append(f"field {_key(f)[0]!r} after local_checks is not indented under a check item")
    for g in gates or []:
        g.plan_wide = True
    return gates or [], problems


def parse_v1_subplan(text: str, slug: str | None = None) -> Plan:
    """A V1 sub-plan: frontmatter, then '### Step N — title' sections with local_checks."""
    fm = _frontmatter(text)
    slug = slug or fm.get("plan") or "plan"
    body = _FRONT.sub("", text, count=1)
    # Steps live in the '## Steps' section. Workers append '### Step N' notes under later
    # sections ('## Findings'); those are not steps (real gh-resolve masters, Oct 13).
    m = re.search(r"(?m)^## Steps\s*$", body)
    if m:
        end = re.search(r"(?m)^## ", body[m.end():])
        steps_end = m.end() + end.start() if end else len(body)
        heads = [h for h in _STEP.finditer(body) if m.end() <= h.start() < steps_end]
    else:
        heads = list(_STEP.finditer(body))
    preamble = body[: heads[0].start()] if heads else body
    plan_gates, fm_problems = _frontmatter_checks(text)
    steps, problems = [], [f"frontmatter {p}" for p in fm_problems]
    for i, h in enumerate(heads):
        sec = body[h.end(): heads[i + 1].start() if i + 1 < len(heads) else len(body)]
        sec = re.split(r"(?m)^## ", sec)[0]
        own, own_problems = _local_checks(sec)
        problems += [f"step {h.group(1)}: {p}" for p in own_problems]
        if not own and _DECLARES_CHECKS.search(sec):
            # V1 preflight AC5. Without this the plan-wide checks ran in its place, silently.
            problems.append(f"step {h.group(1)}: declares local_checks that cannot be parsed "
                            "(bad quoting, or not a YAML block)")
        gates = own or plan_gates
        # "Remove every xfail" (all of the pinned file's tests must now pass) -> must_pass on the
        # first local_checks path. A partial "Remove AC-1's xfail" needs ids; left to the author.
        must = []
        if re.search(r"remove (every|all)( the)? xfails?", sec, re.I) and gates:
            first = next((a for a in gates[0].command[1:] if a.endswith(".py") and "/" in a), None)
            if first:
                must = [first]
        steps.append(Step(must_pass=must, title=(h.group(2) or "").strip() or f"Step {h.group(1)}",
                          instructions=(preamble.strip() + "\n\n### " + h.group(0)[4:] + sec).strip(),
                          gates=gates, scope=list(fm.get("scope_paths") or [])))
    deps = fm.get("depends_on") or []
    return Plan(slug=slug, steps=steps, depends_on=list(deps) if isinstance(deps, list) else [],
                verification=str(fm.get("plan", "")).endswith("-verify")
                or str(fm.get("batch_verification", "")).lower() == "true", problems=problems)


def _registry_files(master_text: str) -> list[str] | None:
    """Sub-plan files named in the '## Sub-plan registry' table (rows numbered in the first
    cell), or None without that section. V1 plan_preflight._extract_table_filenames."""
    i = master_text.find("## Sub-plan registry")
    if i < 0:
        return None
    rest = master_text[i + len("## Sub-plan registry"):]
    nxt = re.search(r"(?m)^## ", rest)
    out: list[str] = []
    for line in (rest[: nxt.start()] if nxt else rest).splitlines():
        cells = [c.strip() for c in line.strip().split("|")]
        if not line.strip().startswith("|") or len(cells) < 3 or not cells[1].isdigit():
            continue
        m = _SUBPLAN_FILE.search(" ".join(cells[2:]))
        if m and m.group(1) not in out and not m.group(1).startswith("MASTER"):
            out.append(m.group(1))
    return out


def parse_v1_master(master: Path) -> BatchSpec:
    """A V1 MASTER file: its linked sub-plan files, in the order they are linked."""
    text = master.read_text()
    seen, plans, problems = [], [], []
    reg = _registry_files(text)
    for name in subplan_names(text):
        seen.append(name)
        sub = master.parent / name
        if sub.exists():
            plans.append(parse_v1_subplan(sub.read_text()))
        elif _SUBPLAN_FILE.fullmatch(name) or name in (reg or []):
            # Was skipped silently: a smaller batch than planned (Codex review, docs/07 §7.4.1).
            # Other links (prose placeholders like ./<name>.md, other docs) are skipped as before.
            problems.append(f"MASTER links {name}, which does not exist")
    if reg is not None:
        linked = {n for n in seen if _SUBPLAN_FILE.fullmatch(n)}
        for n in sorted(set(reg) - linked):
            problems.append(f"sub-plan registry lists {n}, which the MASTER does not link")
        for n in sorted(linked - set(reg)):
            problems.append(f"MASTER links {n}, which the sub-plan registry does not list")
    return BatchSpec(plans=plans, documents=v1_documents(master), problems=problems, source="v1-markdown")


def v1_documents(master: Path) -> dict[str, str]:
    """A V1 MASTER and the sub-plans it links, by the names the plans use to refer to each
    other (a claimed master keeps its original name). gh-resolve P5 batch, Oct 13: every
    attempt spent 1-2 minutes searching the disk for the MASTER its sub-plan says to read."""
    master = Path(master)
    try:
        text = master.read_text()
    except OSError:
        return {}
    docs = {master.name.split(".md")[0] + ".md": text}
    for name in subplan_names(text):
        sub = master.parent / name
        if name not in docs and sub.is_file():
            docs[name] = sub.read_text()
    return docs


# -- submit checks (§2.11.2) --------------------------------------------------------------

def _merge(a: "Step", b: "Step", keep_reds: bool) -> "Step":
    gates, seen = [], set()
    for g in a.gates + b.gates:
        key = (g.adapter, tuple(g.command), g.cwd)
        if key not in seen:
            seen.add(key)
            gates.append(g)
    return Step(title=b.title if not keep_reds else a.title,
                instructions=f"{a.instructions}\n\n--- then, in the same step: {b.title} ---\n\n"
                             f"{b.instructions}",
                gates=gates, expect_red=list(a.expect_red if keep_reds else b.expect_red),
                scope=sorted(set(a.scope) | set(b.scope)),
                must_pass=list(dict.fromkeys(a.must_pass + b.must_pass)))


def merge_v1_ceremony(spec: BatchSpec) -> BatchSpec:
    """V1's red-first pins / implement / neighbour gate pattern is one piece of work in three
    steps, and each step starts a session that re-explores the repo (Oct 13: 19 of 27.5 min of a
    gh-resolve step before its first edit). ilk2's must_pass, base comparison and attribution
    cover what the extra steps were for, so a 'Red-first…' step folds into the next one and a
    trailing 'Neighbour gate…' step into the one before. The red-first step's expected reds
    are dropped: the merged step must turn them green. Verification plans are left alone.
    Judgment call: wrong if merged steps hit the attempt cap; then the planner should split."""
    for plan in spec.plans:
        if plan.verification or len(plan.steps) < 2:
            continue
        steps = list(plan.steps)
        out: list[Step] = []
        i = 0
        while i < len(steps):
            s = steps[i]
            if s.title.lower().startswith("red-first") and i + 1 < len(steps):
                merged = _merge(s, steps[i + 1], keep_reds=False)
                # The next step's gates may check the pins commit ("git log --grep
                # plan:<slug>#step-<i>" then pins_only_lose_xfail.py). Merged, that commit is the
                # step itself, made only after its gates pass: such a gate can never pass
                # (gh-resolve P5 batch, Oct 13). The red-first check covers what it guarded.
                own = re.compile(rf"plan:{re.escape(plan.slug)}#step-{i}(?!\d)")
                merged.gates = [g for g in merged.gates if not own.search(" ".join(g.command))]
                out.append(merged)
                i += 2
                continue
            if s.title.lower().startswith("neighbour gate") and out:
                out[-1] = _merge(out[-1], s, keep_reds=True)
                i += 1
                continue
            out.append(s)
            i += 1
        plan.steps = out
    return spec


def check(spec: BatchSpec, root: Path | None = None, path_dirs: list[str] | None = None) -> list[str]:
    """Every reason to reject the batch at submit, or [] if it may be queued."""
    problems: list[str] = list(spec.problems)
    problems += [f"plan {p.slug}: {x}" for p in spec.plans for x in p.problems]
    slugs = [p.slug for p in spec.plans]
    if not spec.plans:
        problems.append("batch has no plans")
    dup = {s for s in slugs if slugs.count(s) > 1}
    if dup:
        problems.append(f"duplicate plan slugs: {sorted(dup)}")
    for p in spec.plans:
        if not p.steps:
            problems.append(f"plan {p.slug}: no steps")
        for d in p.depends_on:
            if d not in slugs:
                problems.append(f"plan {p.slug}: depends on missing plan {d}")
        for i, s in enumerate(p.steps):
            where = f"plan {p.slug} step {i}"
            if not s.gates:
                problems.append(f"{where}: declares no gate (vacuous)")
            for g in s.gates:
                if g.adapter not in ADAPTERS:
                    problems.append(f"{where}: gate {g.name}: unknown adapter {g.adapter}")
                if g.adapter == "script":
                    problems.append(f"{where}: gate {g.name}: package script {' '.join(g.command)!r} "
                                    "does not resolve to a runner")
                if g.declares_tests and g.adapter == "shell":
                    problems.append(f"{where}: gate {g.name}: a test gate cannot use the shell "
                                    "adapter (no test ids; set declares_tests false for lint/build)")
                _, why = safe_cwd(g.cwd)
                if why:
                    problems.append(f"{where}: gate {g.name}: cwd {g.cwd!r} {why}")
                if not g.command:
                    problems.append(f"{where}: gate {g.name}: empty command")
                elif path_dirs is not None and root is not None:
                    # vitest runs from the project's node_modules, which a setup hook may only
                    # create later; what must be on the pinned PATH is its runtime.
                    exe = "node" if g.adapter == "vitest" else g.command[0]
                    found = (root / g.cwd / exe).exists() if "/" in exe else \
                        shutil.which(exe, path=":".join(path_dirs)) is not None
                    if not found:
                        problems.append(f"{where}: gate {g.name}: executable {exe!r} not on the "
                                        "pinned PATH")
    problems += _cycles(spec)
    if root is not None:
        if not root.exists():
            problems.append(f"execution root {root} does not exist")
        elif not (root / ".git").exists():
            problems.append(f"execution root {root} is not a git worktree")
    return problems


def _cycles(spec: BatchSpec) -> list[str]:
    graph = {p.slug: [d for d in p.depends_on] for p in spec.plans}
    state: dict[str, int] = {}
    out: list[str] = []

    def visit(n: str, path: list[str]) -> None:
        state[n] = 1
        for m in graph.get(n, []):
            if state.get(m) == 1:
                out.append("dependency cycle: " + " -> ".join(path + [n, m]))
            elif m in graph and state.get(m) is None:
                visit(m, path + [n])
        state[n] = 2

    for n in graph:
        if state.get(n) is None:
            visit(n, [])
    return out
