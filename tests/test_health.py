"""telemirror.health: alert on a fast-climbing restart count or a stuck unit
(per project live mirror), and main() must surface a failed alert send, not
exit 0 regardless (the same SPOF class already fixed in telemirror.alert's own
entrypoint)."""

import json

import pytest

from telemirror import health


UNIT = "telemirror@live.service"


def _wire(monkeypatch, tmp_path, props, prev=None):
    state = tmp_path / "state.json"
    if prev is not None:
        state.write_text(json.dumps({UNIT: prev}))
    monkeypatch.setattr(health, "_STATE", state)
    monkeypatch.setattr(health, "_units", lambda: [UNIT])
    monkeypatch.setattr(health, "_show", lambda unit, *ps: {p: str(props[p]) for p in ps if p in props})
    return state


def _problems():
    return [p for _, problems in health.check() for p in problems]


def test_no_problem_when_stable(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "4", "ActiveState": "active"},
          prev={"nrestarts": 3, "active": "active"})
    assert _problems() == []


def test_flapping_alerts(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "9", "ActiveState": "active"},
          prev={"nrestarts": 4, "active": "active"})
    problems = _problems()
    assert any("падает по кругу" in p for p in problems)


def test_a_slow_loop_alerts_at_its_second_check(monkeypatch, tmp_path):
    """Down every ~5-10 min: never 3 restarts a check, nor StartLimitBurst's; one crash alone isn't a loop."""
    state = _wire(monkeypatch, tmp_path,
                  {"NRestarts": "5", "ActiveState": "active"},
                  prev={"nrestarts": 4, "active": "active"})
    assert _problems() == []
    for restarts, looping in (("6", True), ("6", False), ("7", False)):
        _wire(monkeypatch, tmp_path, {"NRestarts": restarts, "ActiveState": "active"},
              prev=json.loads(state.read_text())[UNIT])
        assert bool(_problems()) is looping, restarts


def test_the_replays_and_the_panel_are_checked_too(monkeypatch, tmp_path):
    from telemirror import projects
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    monkeypatch.setattr(projects, "REPO_DIR", tmp_path)
    p = projects.create_project("Демо", "🚀", "sessions/a.jsession")
    assert health._units() == [p.live_unit, p.past_unit, "telemirror-bot.service"]


def test_entering_failed_is_left_to_on_failure(monkeypatch, tmp_path):
    """OnFailure= (telemirror.alert) tells it at once, with the journal: a
    second notice about the same failure from here was noise."""
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "2", "ActiveState": "failed"},
          prev={"nrestarts": 2, "active": "active"})
    assert _problems() == []


def test_a_unit_that_gave_up_isnt_told_as_looping_too(monkeypatch, tmp_path):
    """A replay down on a broken config: 3 restarts and `failed` between two checks."""
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "3", "ActiveState": "failed"},
          prev={"nrestarts": 0, "active": "active"})
    assert _problems() == []


def _loop(monkeypatch, tmp_path, minutes):
    """Checks at ``minutes`` of a unit restarted before each: those that alerted."""
    told = []
    prev = {"nrestarts": 0, "active": "active", "delta": 1}
    for n, minute in enumerate(minutes, 1):
        monkeypatch.setattr(health.time, "time", lambda minute=minute: 1_000_000 + minute * 60)
        state = _wire(monkeypatch, tmp_path, {"NRestarts": n, "ActiveState": "active"}, prev=prev)
        if _problems():
            told.append(minute)
        prev = json.loads(state.read_text())[UNIT]
    return told


def test_a_lasting_loop_is_told_at_once_then_hourly(monkeypatch, tmp_path):
    assert _loop(monkeypatch, tmp_path, range(0, 130, 10)) == [0, 60, 120]


def test_a_loop_alert_not_delivered_is_sent_at_the_next_check(monkeypatch, tmp_path):
    monkeypatch.setattr(health.alert, "journal_tail", lambda unit, lines=15: "boom")
    state = _wire(monkeypatch, tmp_path, {"NRestarts": "9", "ActiveState": "active"},
                  prev={"nrestarts": 4, "active": "active"})
    sent = []
    for restarts, delivered in ((9, False), (10, True), (11, True)):
        _wire(monkeypatch, tmp_path, {"NRestarts": restarts, "ActiveState": "active"},
              prev=json.loads(state.read_text())[UNIT])
        monkeypatch.setattr(health.alert, "send_alert", lambda text, unit, d=delivered: sent.append(d) or d)
        with pytest.raises(SystemExit):
            health.main()
    assert sent == [False, True]  # the third is within the hour


def test_stuck_not_active_twice_alerts(monkeypatch, tmp_path):
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "2", "ActiveState": "activating"},
          prev={"nrestarts": 2, "active": "activating"})
    assert any("две проверки подряд" in p for p in _problems())


def test_first_run_seeds_state_without_alerting(monkeypatch, tmp_path):
    state = _wire(monkeypatch, tmp_path,
                  {"NRestarts": "7", "ActiveState": "active"})
    assert _problems() == []
    assert json.loads(state.read_text())[UNIT]["nrestarts"] == 7


def test_deliberate_stop_for_history_replay_does_not_alert(monkeypatch, tmp_path):
    """telemirror-past@<key>.service's `Conflicts=telemirror@<key>.service`
    cleanly stops the live mirror (ActiveState=inactive) for the whole replay,
    which can run for hours — this must not be mistaken for a stuck unit."""
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "2", "ActiveState": "inactive"},
          prev={"nrestarts": 2, "active": "active"})
    assert _problems() == []

    _wire(monkeypatch, tmp_path,
          {"NRestarts": "2", "ActiveState": "inactive"},
          prev={"nrestarts": 2, "active": "inactive"})
    assert _problems() == []


def test_main_exits_nonzero_when_alert_not_delivered(monkeypatch):
    monkeypatch.setattr(health, "check", lambda: [(UNIT, ["⚠️ x: ActiveState=failed"])])
    monkeypatch.setattr(health.alert, "journal_tail", lambda unit, lines=15: "boom")
    monkeypatch.setattr(health.alert, "send_alert", lambda text, unit: False)
    with pytest.raises(SystemExit) as exc_info:
        health.main()
    assert exc_info.value.code != 0


def test_main_exits_zero_when_alert_delivered(monkeypatch):
    monkeypatch.setattr(health, "check", lambda: [(UNIT, ["⚠️ x: ActiveState=failed"])])
    monkeypatch.setattr(health.alert, "journal_tail", lambda unit, lines=15: "boom")
    monkeypatch.setattr(health.alert, "send_alert", lambda text, unit: True)
    with pytest.raises(SystemExit) as exc_info:
        health.main()
    assert exc_info.value.code == 0


def test_main_exits_zero_and_skips_alert_when_no_problems(monkeypatch):
    monkeypatch.setattr(health, "check", list)

    def _no_alert(text, unit):
        raise AssertionError("must not send an alert when nothing's wrong")

    monkeypatch.setattr(health.alert, "send_alert", _no_alert)
    with pytest.raises(SystemExit) as exc_info:
        health.main()
    assert exc_info.value.code == 0


def test_failed_state_alerts_only_once(monkeypatch, tmp_path):
    """OnFailure= already alerts on entering `failed`; health must not repeat
    the same ActiveState=failed alert on every 10-minute tick after that."""
    _wire(monkeypatch, tmp_path,
          {"NRestarts": "2", "ActiveState": "failed"},
          prev={"nrestarts": 2, "active": "failed"})
    assert _problems() == []


def test_each_project_unit_is_checked_on_its_own(monkeypatch, tmp_path):
    state = tmp_path / "state.json"
    state.write_text(json.dumps({
        "telemirror@a.service": {"nrestarts": 1, "active": "active"},
        "telemirror@b.service": {"nrestarts": 1, "active": "active"},
    }))
    props = {
        "telemirror@a.service": {"NRestarts": "1", "ActiveState": "active"},
        "telemirror@b.service": {"NRestarts": "9", "ActiveState": "active"},
    }
    monkeypatch.setattr(health, "_STATE", state)
    monkeypatch.setattr(health, "_units", lambda: list(props))
    monkeypatch.setattr(health, "_show", lambda unit, *ps: {p: props[unit][p] for p in ps})
    found = health.check()
    assert [unit for unit, _ in found] == ["telemirror@b.service"]
    assert json.loads(state.read_text())["telemirror@b.service"]["nrestarts"] == 9


def test_a_systemctl_failure_is_no_state(monkeypatch, tmp_path):
    """Empty output (systemctl failed) twice in a row isn't «stuck», and the
    saved state isn't overwritten with it."""
    prev = {"nrestarts": 2, "active": "activating"}
    state = _wire(monkeypatch, tmp_path, {}, prev=prev)
    assert _problems() == []
    assert _problems() == []
    assert json.loads(state.read_text()) == {UNIT: prev}


def test_a_systemctl_timeout_doesnt_stop_the_check(monkeypatch, tmp_path):
    import subprocess

    _wire(monkeypatch, tmp_path, {})

    def hang(unit, *props):
        raise subprocess.TimeoutExpired("systemctl", 10)

    monkeypatch.setattr(health, "_show", hang)
    assert _problems() == []
