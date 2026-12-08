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


# -- clock.boot_time: sysctl kern.boottime -> /proc/stat btime ---------------------------------

def test_boot_time_reads_btime_from_proc_stat_on_linux(linux, monkeypatch, tmp_path):
    stat = tmp_path / "stat"
    stat.write_text("cpu  1 2 3\nintr 5\nctxt 9\nbtime 1765150000\nprocesses 7\n")
    monkeypatch.setattr(clock, "PROC_STAT", stat)
    _no_subprocess(clock, monkeypatch)
    assert clock.boot_time() == 1765150000


def test_a_proc_stat_without_btime_raises_rather_than_guessing(linux, monkeypatch, tmp_path):
    stat = tmp_path / "stat"
    stat.write_text("cpu  1 2 3\n")
    monkeypatch.setattr(clock, "PROC_STAT", stat)
    with pytest.raises(RuntimeError, match="btime"):
        clock.boot_time()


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
    assert f"Environment=ILK2_HOME={os.environ['ILK2_HOME']}" in sup
    hs = (tmp_path / "units" / release.HEALTH_UNIT).read_text()
    assert f"ExecStart={py} -m ilk2 health" in hs and "Type=oneshot" in hs
    assert "ILK2_KICKSTART_CMD" not in hs  # health's Linux default restarts the unit
    tm = (tmp_path / "units" / release.HEALTH_TIMER).read_text()
    assert "OnUnitActiveSec=60" in tm and "WantedBy=timers.target" in tm  # StartInterval 60
    assert calls == [("daemon-reload",), ("enable", "--now", release.SUPERVISOR_UNIT,
                                          release.HEALTH_TIMER)]
    assert sorted(out["agents"]) == sorted(str(tmp_path / "units" / n) for n in
                                           (release.SUPERVISOR_UNIT, release.HEALTH_UNIT,
                                            release.HEALTH_TIMER))


def test_install_without_load_starts_nothing_on_linux(ilk, linux, monkeypatch, tmp_path):
    monkeypatch.setattr(release, "UNITS", tmp_path / "units")
    monkeypatch.setattr(release, "_systemctl", lambda *a, check=True: pytest.fail("systemctl ran"))
    release.install(_fake_release().name, load=False)
    assert (tmp_path / "units" / release.SUPERVISOR_UNIT).exists()


def test_uninstall_disables_and_removes_the_units_on_linux(ilk, linux, monkeypatch, tmp_path):
    units = tmp_path / "units"
    units.mkdir()
    for n in (release.SUPERVISOR_UNIT, release.HEALTH_UNIT, release.HEALTH_TIMER):
        (units / n).write_text("x")
    monkeypatch.setattr(release, "UNITS", units)
    calls = []
    monkeypatch.setattr(release, "_systemctl", lambda *a, check=True: calls.append(a))
    release.uninstall()
    assert list(units.iterdir()) == []
    assert calls[0] == ("disable", "--now", release.SUPERVISOR_UNIT, release.HEALTH_TIMER)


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
    assert "launchd" not in out and "systemctl" in seen


# -- notify: osascript -> the notify log -----------------------------------------------------

def test_a_desktop_notice_is_logged_not_osascripted_off_macos(ilk, linux, monkeypatch):
    monkeypatch.delenv("ILK2_NOTIFY", raising=False)
    _no_subprocess(notify, monkeypatch)
    notify._macos("ilk2 needs you", "batch b-1 is blocked")
    from ilk2 import paths
    assert "batch b-1 is blocked" in (paths.logs() / "notify.log").read_text()


# -- live, on a real Linux host only ---------------------------------------------------------

@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="live Linux check")
def test_live_boot_time_and_free_memory_on_this_linux_host():
    clock.boot_time.cache_clear()
    bt = clock.boot_time()
    with open("/proc/uptime") as f:
        up = float(f.read().split()[0])
    assert abs((time.time() - up) - bt) < 5
    assert supervisor.free_memory() > 0
