"""ilk2 on a Linux host (fleet c: WSL2 on zhan66, Chad Dec 8, inluck-net/gh-resolve#211 option B).

Each macOS-only call has a Linux twin; macOS keeps its path. The platform is patched, so every
test except the two live ones runs on both OSes.
"""

import json
import os
import subprocess
import sys
import time

import pytest

from ilk2 import clock, health, notify, release, supervisor


@pytest.fixture
def linux(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    clock.boot_time.cache_clear()
    yield
    clock.boot_time.cache_clear()


def _no_subprocess(module, monkeypatch):
    def refuse(*a, **k):
        raise AssertionError(f"ran {a[0] if a else k.get('args')}: Linux must not shell out here")
    monkeypatch.setattr(module.subprocess, "run", refuse)


# -- clock.boot_time: sysctl kern.boottime -> the kernel boot_id ------------------------------
# Not /proc/stat btime: it follows wall-clock steps (WSL moved it 4 s in 30 min on fleet c),
# and a changed boot_time reads as a reboot, which writes off every live run.

def test_boot_time_is_the_boot_id_on_linux(linux, monkeypatch, tmp_path):
    bid = tmp_path / "boot_id"
    bid.write_text("3f1c2a9e-7b44-4d0e-9a51-0c6b2e8d7f10\n")
    monkeypatch.setattr(clock, "BOOT_ID", bid)
    _no_subprocess(clock, monkeypatch)
    v = clock.boot_time()
    assert v == int("3f1c2a9e7b444d0e9a510c6b2e8d7f10", 16) >> 65
    assert 0 < v < 2**63  # fits the INTEGER boot_time columns


def test_a_malformed_boot_id_raises_rather_than_guessing(linux, monkeypatch, tmp_path):
    bid = tmp_path / "boot_id"
    bid.write_text("\n")
    monkeypatch.setattr(clock, "BOOT_ID", bid)
    with pytest.raises(RuntimeError, match="boot_id"):
        clock.boot_time()


# -- procs.start_time: ps lstart -> /proc/<pid>/stat starttime ---------------------------------
# lstart is boot time + ticks, rendered on the wall clock: a WSL clock step moved one live
# supervisor from 20:44:49 to 20:44:51, health called it gone and restarted it every minute.

def test_start_time_is_proc_stat_ticks_on_linux(linux, monkeypatch, tmp_path):
    from ilk2 import procs
    (tmp_path / "42").mkdir()
    rest = "S 1 42 42 0 -1 4194304 1 0 0 0 9 2 0 0 20 0 1 0 1492717 29880320 5510"
    (tmp_path / "42" / "stat").write_text(f"42 (py thon) x) {rest}")  # ')' and ' ' in comm
    monkeypatch.setattr(procs, "PROC", tmp_path)
    _no_subprocess(procs, monkeypatch)
    assert procs.start_time(42) == "ticks:1492717"
    assert procs.is_same_process(42, "ticks:1492717")
    assert procs.start_time(43) is None  # gone


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="live Linux check")
def test_live_identity_ignores_the_wall_clock(monkeypatch):
    """Identity read with the wall clock moved a day still matches: it never consults it."""
    from ilk2 import procs
    clock.boot_time.cache_clear()
    pid, start, boot = os.getpid(), procs.start_time(os.getpid()), clock.boot_time()
    monkeypatch.setattr(time, "time", lambda: 86400.0)
    clock.boot_time.cache_clear()
    assert procs.is_same_process(pid, start)
    assert clock.boot_time() == boot
    other = subprocess.run([sys.executable, "-c", "from ilk2 import clock; print(clock.boot_time())"],
                           capture_output=True, text=True, check=True).stdout.strip()
    assert int(other) == boot  # one value per boot, across processes
    clock.boot_time.cache_clear()


# -- supervisor.free_memory: vm_stat -> /proc/meminfo MemAvailable ----------------------------

MEMINFO = "MemTotal:       46137344 kB\nMemFree:         1000000 kB\nMemAvailable:   40000000 kB\n"


def test_free_memory_is_memavailable_on_linux(linux, monkeypatch, tmp_path):
    mi = tmp_path / "meminfo"
    mi.write_text(MEMINFO)
    monkeypatch.setattr(supervisor, "PROC_MEMINFO", mi)
    _no_subprocess(supervisor, monkeypatch)
    assert supervisor.free_memory() == 40000000 * 1024


def test_a_meminfo_without_memavailable_raises_rather_than_reading_zero(linux, monkeypatch, tmp_path):
    mi = tmp_path / "meminfo"
    mi.write_text("MemTotal:       46137344 kB\n")
    monkeypatch.setattr(supervisor, "PROC_MEMINFO", mi)
    with pytest.raises(RuntimeError, match="MemAvailable"):
        supervisor.free_memory()


# -- health: launchctl kickstart -> systemctl --user restart ----------------------------------

def test_health_restarts_the_systemd_supervisor_unit_on_linux(linux, monkeypatch):
    monkeypatch.delenv("ILK2_KICKSTART_CMD", raising=False)
    assert health.kickstart_cmd() == ["systemctl", "--user", "restart", release.SUPERVISOR_UNIT]


def test_the_override_still_wins_on_linux(linux, monkeypatch):
    monkeypatch.setenv("ILK2_KICKSTART_CMD", json.dumps(["/bin/true"]))
    assert health.kickstart_cmd() == ["/bin/true"]


def test_macos_keeps_launchctl_kickstart(monkeypatch):
    monkeypatch.setattr(sys, "platform", "darwin")
    monkeypatch.delenv("ILK2_KICKSTART_CMD", raising=False)
    assert health.kickstart_cmd()[:3] == ["launchctl", "kickstart", "-k"]


# -- release.install / uninstall: LaunchAgents -> systemd user units --------------------------

def _fake_release(version="0.0.1+gtest"):
    rel = release.releases() / version
    (rel / "venv" / "bin").mkdir(parents=True)
    (rel / "manifest.json").write_text(json.dumps({"version": version}))
    return rel


def test_install_writes_and_enables_systemd_units_on_linux(ilk, linux, monkeypatch, tmp_path):
    monkeypatch.setattr(release, "UNITS", tmp_path / "units")
    monkeypatch.setattr(release, "AGENTS", tmp_path / "agents")
    calls = []
    monkeypatch.setattr(release, "_systemctl", lambda *a, check=True: calls.append(a))
    rel = _fake_release()
    out = release.install(rel.name, load=True)
    assert os.path.realpath(release.current()) == str(rel)
    assert not (tmp_path / "agents").exists()  # no plist on Linux
    py = f"{release.current()}/venv/bin/python"
    sup = (tmp_path / "units" / release.SUPERVISOR_UNIT).read_text()
    assert f"ExecStart={py} -m ilk2 supervise" in sup
    assert "Restart=always" in sup and "WantedBy=default.target" in sup  # launchd KeepAlive
    # a supervisor restart (health, upgrade) leaves the drivers running, as kickstart -k does
    assert "KillMode=process" in sup
    assert f"Environment=ILK2_HOME={os.environ['ILK2_HOME']}" in sup
    hs = (tmp_path / "units" / release.HEALTH_UNIT).read_text()
    assert f"ExecStart={py} -m ilk2 health" in hs and "Type=oneshot" in hs
    assert "ILK2_KICKSTART_CMD" not in hs  # health's Linux default restarts the unit
    tm = (tmp_path / "units" / release.HEALTH_TIMER).read_text()
    assert "OnUnitActiveSec=60" in tm and "WantedBy=timers.target" in tm  # StartInterval 60
    gs = (tmp_path / "units" / release.GC_UNIT).read_text()
    assert f"ExecStart={py} -m ilk2 gc --apply" in gs and "Type=oneshot" in gs
    gt = (tmp_path / "units" / release.GC_TIMER).read_text()
    assert "OnCalendar=*-*-* 04:17:00" in gt and "WantedBy=timers.target" in gt  # once a day
    assert calls == [("daemon-reload",), ("enable", "--now", release.SUPERVISOR_UNIT,
                                          release.HEALTH_TIMER, release.GC_TIMER)]
    assert sorted(out["agents"]) == sorted(str(tmp_path / "units" / n) for n in
                                           (release.SUPERVISOR_UNIT, release.HEALTH_UNIT,
                                            release.HEALTH_TIMER, release.GC_UNIT,
                                            release.GC_TIMER))


def test_install_without_load_starts_nothing_on_linux(ilk, linux, monkeypatch, tmp_path):
    monkeypatch.setattr(release, "UNITS", tmp_path / "units")
    monkeypatch.setattr(release, "_systemctl", lambda *a, check=True: pytest.fail("systemctl ran"))
    release.install(_fake_release().name, load=False)
    assert (tmp_path / "units" / release.SUPERVISOR_UNIT).exists()


def test_uninstall_disables_and_removes_the_units_on_linux(ilk, linux, monkeypatch, tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    for n in (release.SUPERVISOR_UNIT, release.HEALTH_UNIT, release.HEALTH_TIMER,
              release.GC_UNIT, release.GC_TIMER):
        (units / n).write_text("x")
    monkeypatch.setattr(release, "UNITS", units)
    calls = []
    monkeypatch.setattr(release, "_systemctl", lambda *a, check=True: calls.append(a))
    release.uninstall()
    assert list(units.iterdir()) == []
    assert calls[0] == ("disable", "--now", release.SUPERVISOR_UNIT, release.HEALTH_TIMER,
                        release.GC_TIMER)


# -- doctor: launchctl print -> systemctl --user is-active ------------------------------------

def test_doctor_reads_systemd_units_on_linux(ilk, linux, monkeypatch, capsys):
    from ilk2 import cli
    seen = []

    def fake_run(args, **k):
        seen.append(args[0])
        assert args[0] != "launchctl"
        return subprocess.CompletedProcess(args, 0, stdout="active\n", stderr="")
    monkeypatch.setattr(subprocess, "run", fake_run)
    cli.doctor()
    out = capsys.readouterr().out
    assert f"systemd {release.SUPERVISOR_UNIT}: active" in out
    assert f"systemd {release.HEALTH_TIMER}: active" in out
    assert f"systemd {release.GC_TIMER}: active" in out
    assert "launchd" not in out and "systemctl" in seen


# -- notify: osascript -> the notify log -----------------------------------------------------

def test_a_desktop_notice_is_logged_not_osascripted_off_macos(ilk, linux, monkeypatch):
    monkeypatch.delenv("ILK2_NOTIFY", raising=False)
    _no_subprocess(notify, monkeypatch)
    notify._macos("ilk2 needs you", "batch b-1 is blocked")
    from ilk2 import paths
    assert "batch b-1 is blocked" in (paths.logs() / "notify.log").read_text()


# -- worker sandbox: sandbox-exec (Seatbelt) -> bubblewrap -----------------------------------

def _attempt(tmp_path):
    from ilk2 import worker
    files = worker.AttemptFiles(tmp_path / "store" / "attempt")
    for d in (files.tmp, files.config, files.logs):
        d.mkdir(parents=True)
    wt = tmp_path / "store" / "worktrees" / "b-1"
    wt.mkdir(parents=True)
    return worker, files, wt


def test_bwrap_masks_private_dirs_then_binds_the_allowed_ones(tmp_path):
    worker, files, wt = _attempt(tmp_path)
    secret = tmp_path / "manager-home"
    secret.mkdir()
    args = worker.bwrap_args(wt, files, [str(tmp_path / "gone")],
                             private=[str(tmp_path / "store"), str(secret), str(tmp_path / "nope")])
    assert args[:9] == ["bwrap", "--ro-bind", "/", "/", "--dev-bind", "/dev", "/dev", "--tmpfs",
                        "/tmp"] and args[-1] == "--"
    assert "--die-with-parent" not in args  # the worker gets its TERM grace, as under sandbox-exec
    masks = [args[i + 1] for i, a in enumerate(args) if a == "--tmpfs"]
    binds = [args[i + 1] for i, a in enumerate(args) if a == "--bind"]
    assert masks == ["/tmp", str(tmp_path / "store"), str(secret)]  # a missing private dir: skipped
    assert binds == [os.path.realpath(p) for p in (wt, files.tmp, files.config, files.logs)]
    # allowed binds come after every mask, so the worktree inside the masked store stays writable
    assert max(i for i, a in enumerate(args) if a == "--tmpfs") < min(
        i for i, a in enumerate(args) if a == "--bind")


def test_dispatch_runs_the_worker_inside_bwrap_on_linux(linux, monkeypatch, tmp_path):
    worker, files, wt = _attempt(tmp_path)
    cfg = worker.WorkerConfig(template=tmp_path / "no-template", hook=False)
    worker.prepare(cfg, files, wt, [])
    seen = {}

    class Stop(Exception):
        pass

    def fake_popen(argv, **k):
        seen["argv"] = argv
        raise Stop
    monkeypatch.setattr(worker.subprocess, "Popen", fake_popen)
    with pytest.raises(Stop):
        worker.dispatch(cfg, files, wt, "do the step")
    assert seen["argv"][0] == "bwrap" and "/usr/bin/sandbox-exec" not in seen["argv"]
    cut = seen["argv"].index("--")
    assert seen["argv"][cut + 1] == cfg.claude_bin
    assert ["--bind", os.path.realpath(wt), os.path.realpath(wt)] == seen["argv"][
        seen["argv"].index(os.path.realpath(wt)) - 1:seen["argv"].index(os.path.realpath(wt)) + 2]


@pytest.mark.skipif(not sys.platform.startswith("linux") or not __import__("shutil").which("bwrap"),
                    reason="live bubblewrap check")
def test_live_the_sandbox_confines_writes_and_hides_private_dirs(tmp_path):
    worker, files, wt = _attempt(tmp_path)
    secret = tmp_path / "manager-home"
    secret.mkdir()
    (secret / "settings.json").write_text("token")
    (tmp_path / "store" / "state.db").write_text("store")
    outside = tmp_path / "outside.txt"
    script = (f"echo ok > {wt}/edit.py; echo x > {outside}; echo t > /tmp/scratch;"
              f" cat {secret}/settings.json; cat {tmp_path}/store/state.db; exit 0")
    args = worker.bwrap_args(wt, files, private=[str(tmp_path / "store"), str(secret)])
    p = subprocess.run([*args, "/bin/sh", "-c", script], capture_output=True, text=True)
    assert (wt / "edit.py").read_text() == "ok\n"            # the worktree is writable
    assert not outside.exists()                              # nothing outside the allow-list
    assert "token" not in p.stdout and "store" not in p.stdout  # private dirs read as empty
    assert not os.path.exists("/tmp/scratch") or open("/tmp/scratch").read() != "t\n"


# -- procs.processes_in: libproc.dylib -> /proc/<pid>/cwd ------------------------------------

def test_processes_in_reads_cwd_links_from_proc_on_linux(linux, monkeypatch, tmp_path):
    from ilk2 import procs
    root = tmp_path / "wt"
    (root / "sub").mkdir(parents=True)
    fake = tmp_path / "proc"
    for pid, cwd, comm in ((11, root, "bun"), (12, root / "sub", "node"),
                           (13, tmp_path / "wt-other", "zsh"), (14, None, "gone")):
        d = fake / str(pid)
        d.mkdir(parents=True)
        (d / "comm").write_text(comm + "\n")
        if cwd is not None:
            os.symlink(cwd, d / "cwd")  # a dangling link is fine: readlink never follows it
    (fake / "self").mkdir()
    monkeypatch.setattr(procs, "PROC", fake)
    monkeypatch.setattr(procs, "_libproc", lambda: pytest.fail("libproc on Linux"))
    assert sorted(procs.processes_in(root)) == [(11, "bun"), (12, "node")]


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="live Linux check")
def test_live_processes_in_finds_a_child_in_the_root(tmp_path):
    from ilk2 import procs
    p = subprocess.Popen(["sleep", "30"], cwd=tmp_path)
    try:
        assert (p.pid, "sleep") in procs.processes_in(tmp_path)
        assert [r for r in procs.sweep(tmp_path) if r[0] == p.pid]
        assert p.wait(timeout=5) == -9
    finally:
        p.kill()


def test_an_unreaped_zombie_is_not_the_same_process_on_linux(linux, monkeypatch, tmp_path):
    from ilk2 import procs
    (tmp_path / "77").mkdir()
    (tmp_path / "77" / "stat").write_text("77 (python3 (x)) Z 1 77 77 0 -1")  # ')' in comm
    monkeypatch.setattr(procs, "PROC", tmp_path)
    _no_subprocess(procs, monkeypatch)
    assert procs.start_time(77) is None
    assert not procs.is_same_process(77, "ticks:1492717")


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="live Linux check")
def test_live_a_zombie_child_reads_as_gone():
    from ilk2 import procs
    p = subprocess.Popen(["true"])
    started = None
    for _ in range(50):  # until it has exited, unreaped (we do not wait() yet)
        if open(f"/proc/{p.pid}/stat").read().rsplit(")", 1)[1].split()[0] == "Z":
            break
        started = started or procs.start_time(p.pid)
        time.sleep(0.05)
    assert procs.start_time(p.pid) is None
    p.wait()


# -- live, on a real Linux host only ---------------------------------------------------------

@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="live Linux check")
def test_live_boot_time_and_free_memory_on_this_linux_host():
    clock.boot_time.cache_clear()
    with open("/proc/sys/kernel/random/boot_id") as f:
        assert clock.boot_time() == clock.linux_boot_id(f.read())
    assert supervisor.free_memory() > 0
