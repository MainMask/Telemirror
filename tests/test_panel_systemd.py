"""systemctl/journalctl adapter: parsing and the unit whitelist (no real systemd)."""

import logging

import pytest

from bot.systemd import Systemd, SystemdError, parse_show
from telemirror import projects
from tests.conftest import run


@pytest.fixture
def demo(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(projects, "REPO_DIR", tmp_path)
    return projects.create_project("Демо", "🧪", "s.jsession")

SHOW_ACTIVE = """\
ActiveState=active
SubState=running
Result=success
ActiveEnterTimestamp=@1763380000
InactiveEnterTimestamp=@1763370000
NRestarts=3
MemoryCurrent=524288000
InvocationID=0123456789abcdef0123456789abcdef
LoadState=loaded
"""

SHOW_NEVER_RAN = """\
ActiveState=inactive
SubState=dead
Result=success
ActiveEnterTimestamp=
InactiveEnterTimestamp=
NRestarts=0
MemoryCurrent=[not set]
InvocationID=
LoadState=loaded
"""


def test_parse_show_active():
    st = parse_show(SHOW_ACTIVE)
    assert st.running and st.active == "active" and st.sub == "running"
    assert st.since == 1763380000  # ActiveEnterTimestamp while active
    assert st.restarts == 3 and st.memory == 524288000
    assert st.invocation == "0123456789abcdef0123456789abcdef"


def test_parse_show_never_ran():
    st = parse_show(SHOW_NEVER_RAN)
    assert not st.running and st.since is None and st.memory is None and st.invocation == ""


class _Recorder:
    def __init__(self, rc=0, out=""):
        self.calls: list = []
        self.rc, self.out = rc, out

    async def __call__(self, argv):
        self.calls.append(list(argv))
        return self.rc, self.out


def test_commands_use_no_block_and_whitelist(demo):
    rec = _Recorder(out=SHOW_ACTIVE)
    sd = Systemd(runner=rec)
    run(sd.restart(demo.live_unit))
    run(sd.show(demo.past_unit))
    run(sd.journal(demo.task_unit, 15, invocation="abc", grep=r"\[Progress\]"))
    run(sd.show("telemirror-health.timer"))
    assert rec.calls[0] == ["systemctl", "--no-block", "reset-failed", "telemirror@demo.service"]
    assert rec.calls[1] == ["systemctl", "--no-block", "restart", "telemirror@demo.service"]
    assert rec.calls[2][:4] == ["systemctl", "show", "telemirror-past@demo.service", "--timestamp=unix"]
    assert rec.calls[3] == [
        "journalctl", "-u", "telemirror-task@demo.service", "-n", "15", "--no-pager",
        "-o", "cat", "_SYSTEMD_INVOCATION_ID=abc", "--grep", r"\[Progress\]",
    ]
    with pytest.raises(ValueError):
        run(sd.stop("sshd.service"))
    with pytest.raises(ValueError):
        run(sd.stop("telemirror@other.service"))  # no such project
    with pytest.raises(ValueError):
        run(sd.journal("telemirror@demo.service; rm -rf /", 1))


def test_a_restart_resets_the_start_limit_and_goes_on_when_it_cant(demo):
    """The panel's restarts count towards StartLimitBurst: reset first, or a
    session's mirrors restarted on every change end up failed. A unit no longer
    loaded can't be reset — and has nothing to reset: restarted all the same."""
    calls = []

    async def not_loaded(argv):
        calls.append(argv[2])
        return (1, "Unit not loaded.") if argv[2] == "reset-failed" else (0, "")

    run(Systemd(runner=not_loaded).restart(demo.live_unit))
    assert calls == ["reset-failed", "restart"]


@pytest.mark.parametrize("verb", ["start", "enable"])
def test_a_start_resets_the_start_limit_too(demo, verb):
    """A unit that gave up refuses a start («repeated too quickly») for up to an hour."""
    rec = _Recorder()
    run(getattr(Systemd(runner=rec), verb)(demo.live_unit))
    assert [c[2] for c in rec.calls] == ["reset-failed", "start"]


def test_a_refused_reset_is_said_and_the_restart_goes_on(demo, caplog):
    """polkit's rule not reinstalled (deploy/bootstrap.sh): the restarts count
    again — said in the panel's journal, not silently."""
    calls = []

    async def refused(argv):
        calls.append(argv[2])
        return (1, "Access denied") if argv[2] == "reset-failed" else (0, "")

    with caplog.at_level(logging.WARNING):
        run(Systemd(runner=refused).restart(demo.live_unit))
    assert calls == ["reset-failed", "restart"]
    assert "reset-failed telemirror@demo.service failed" in caplog.text and "Access denied" in caplog.text


def test_errors_surface(demo):
    sd = Systemd(runner=_Recorder(rc=1, out="Access denied"))
    with pytest.raises(SystemdError, match="Access denied"):
        run(sd.start(demo.live_unit))
    # journalctl --grep with no match exits 1 — that's "no lines", not an error
    assert run(Systemd(runner=_Recorder(rc=1, out="")).journal(demo.live_unit, 5, grep="x")) == ""


def test_show_many_is_one_call_in_argument_order(demo, monkeypatch):
    """The watcher's round: every unit in one systemctl call, each project's
    file read once to check its units."""
    loads = []
    real = projects.load_project
    monkeypatch.setattr("bot.systemd.load_project", lambda key: loads.append(key) or real(key))
    rec = _Recorder(out=SHOW_ACTIVE + "\n" + SHOW_NEVER_RAN + "\n" + SHOW_ACTIVE)
    states = run(Systemd(runner=rec).show_many(list(demo.units)))
    assert len(rec.calls) == 1 and rec.calls[0][2:5] == list(demo.units)
    assert [st.running for st in states] == [True, False, True]
    assert loads == ["demo"]


def test_show_many_refuses_a_short_answer(demo):
    rec = _Recorder(out=SHOW_ACTIVE)
    with pytest.raises(SystemdError):
        run(Systemd(runner=rec).show_many(list(demo.units)))


def test_a_unit_that_fails_its_check_doesnt_hide_the_others(demo):
    """Its project deleted meanwhile: that unit alone is unknown, the rest are asked one by one."""
    from bot import status

    rec = _Recorder(out=SHOW_ACTIVE)
    states = run(status.unit_states(Systemd(runner=rec), ["telemirror@ghost.service", demo.live_unit]))
    assert states[0] is None and states[1].running


def test_enable_and_disable_keep_the_boot_list(demo):
    """No ``systemctl enable`` (the panel's user has no right to it): start/stop
    plus projects.autostart_path(), which telemirror-autostart.service reads on boot."""
    rec = _Recorder()
    sysd = Systemd(runner=rec)
    run(sysd.enable(demo.live_unit))
    run(sysd.enable("telemirror-health.timer"))
    assert rec.calls == [["systemctl", "--no-block", "reset-failed", demo.live_unit],
                         ["systemctl", "--no-block", "start", demo.live_unit],
                         ["systemctl", "--no-block", "start", "telemirror-health.timer"]]
    assert projects.autostart_path().read_text() == f"telemirror-health.timer\n{demo.live_unit}\n"
    run(sysd.disable(demo.live_unit))
    assert rec.calls[-1] == ["systemctl", "--no-block", "stop", demo.live_unit]
    assert projects.autostart_units() == ["telemirror-health.timer"]


def test_a_failed_start_isnt_listed_a_failed_stop_is_unlisted(demo):
    sysd = Systemd(runner=_Recorder(rc=1, out="Access denied"))
    with pytest.raises(SystemdError):
        run(sysd.enable(demo.live_unit))
    assert projects.autostart_units() == []
    projects.set_autostart(demo.live_unit, True)
    with pytest.raises(SystemdError):
        run(sysd.disable(demo.live_unit))
    assert projects.autostart_units() == []
    with pytest.raises(ValueError):  # not ours: neither listed nor run
        run(Systemd(runner=_Recorder()).enable("sshd.service"))
    assert projects.autostart_units() == []
