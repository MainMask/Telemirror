"""Notification rules (transitions only, baseline on the first poll) and the
shared-session turns: a paused mirror comes back once the unit it yielded to
is over."""

import pytest

from bot import turns
from bot.runtime import Runtime
from bot.systemd import Systemd, SystemdError, parse_show
from bot.watcher import Watcher
from telemirror import projects
from tests._panel import SHOW, FakeSystemd
from tests.conftest import run


def _st(active, result="success", restarts=0, invocation="abc"):
    text = SHOW.format(active=active, sub="x", result=result)
    text = text.replace("NRestarts=0", f"NRestarts={restarts}")
    text = text.replace("InvocationID=abc", f"InvocationID={invocation}")
    return parse_show(text)


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(projects, "REPO_DIR", tmp_path)
    a = projects.create_project("Альфа", "🅰️", "sessions/one.jsession")
    b = projects.create_project("Бета", "🅱️", "sessions/one.jsession")
    return a, b


def _texts(notices):
    return [n.text for n in notices]


def test_first_poll_is_baseline(pair):
    a, _ = pair
    w = Watcher()
    assert w.step({(a, a.live_unit): _st("failed"), (a, a.past_unit): _st("inactive")}) == []


def test_task_finished_ok_and_failed(pair):
    """A failed run isn't told here: OnFailure= (telemirror.alert) does — one notice."""
    a, _ = pair
    w = Watcher()
    w.step({(a, a.past_unit): _st("active"), (a, a.task_unit): _st("active")})
    out = w.step({(a, a.past_unit): _st("failed", result="exit-code"), (a, a.task_unit): _st("inactive")})
    assert _texts(out) == ["✅ 🅰️ Альфа · инструмент: закончилось успешно."]
    assert (out[0].nav.s, out[0].nav.p, out[0].nav.i) == ("unit", a.key, 2)
    assert w.step({(a, a.past_unit): _st("failed", result="exit-code"), (a, a.task_unit): _st("inactive")}) == []


def test_short_run_between_polls_is_noticed(pair):
    a, _ = pair
    w = Watcher()
    w.step({(a, a.task_unit): _st("inactive", invocation="one")})
    assert len(w.step({(a, a.task_unit): _st("inactive", invocation="two")})) == 1


def test_mirror_failed_back_and_crash_cooldown(pair):
    a, b = pair
    now = [0.0]
    w = Watcher(clock=lambda: now[0])
    w.step({(a, a.live_unit): _st("active"), (b, b.live_unit): _st("active")})
    assert _texts(w.step({(a, a.live_unit): _st("active", restarts=1)})) == [
        "⚠️ 🅰️ Альфа · зеркало: упало и запущено снова автоматически (1 раз за всё время)."
    ]
    now[0] = 60
    assert w.step({(a, a.live_unit): _st("active", restarts=2)}) == []  # within the cooldown
    # the cooldown is per mirror: another project's crash is still reported
    assert len(w.step({(b, b.live_unit): _st("active", restarts=1)})) == 1
    assert w.step({(a, a.live_unit): _st("failed", restarts=2)}) == []  # OnFailure= tells it
    assert "снова работает" in _texts(w.step({(a, a.live_unit): _st("active", restarts=2)}))[0]
    now[0] = 10_000
    assert len(w.step({(a, a.live_unit): _st("active", restarts=3)})) == 1


def test_a_replay_restarted_after_a_crash_is_told(pair):
    """A replay crashing every couple of hours never reaches ``failed`` nor the
    health check's rate: without this it stands still for days unnoticed."""
    a, _ = pair
    now = [0.0]
    w = Watcher(clock=lambda: now[0])
    w.step({(a, a.past_unit): _st("active")})
    assert _texts(w.step({(a, a.past_unit): _st("activating", restarts=1)})) == [
        "⚠️ 🅰️ Альфа · копирование истории: упало и запущено снова автоматически (1 раз за всё время)."
    ]
    assert w.step({(a, a.past_unit): _st("active", restarts=1, invocation="two")}) == []
    now[0] = 10_000
    assert w.step({(a, a.past_unit): _st("failed", restarts=2)}) == []  # OnFailure= tells it
    w.step({(a, a.past_unit): _st("active", restarts=2)})
    # restarted and finished between two polls: the end is what's told
    assert _texts(w.step({(a, a.past_unit): _st("inactive", restarts=3)})) == [
        "✅ 🅰️ Альфа · копирование истории: закончилось успешно."
    ]


def test_systemctl_failure_keeps_baseline(pair):
    a, _ = pair
    w = Watcher()
    w.step({(a, a.past_unit): _st("active")})
    assert w.step({(a, a.past_unit): None}) == []
    assert len(w.step({(a, a.past_unit): _st("inactive")})) == 1


# ── turns on a shared session ───────────────────────────────────────────────


def test_a_run_on_a_shared_session_pauses_and_later_resumes(pair):
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    paused = run(turns.start(sysd, Runtime(), a, a.past_unit))
    assert [u for _, u in paused] == [b.live_unit]
    assert ["systemctl", "--no-block", "stop", b.live_unit] in fake.calls  # paused, still enabled
    assert ["systemctl", "--no-block", "start", a.past_unit] in fake.calls
    assert turns.load()[0]["resume"] == [b.live_unit]

    fake.states = {a.past_unit: "active"}
    assert run(turns.due(sysd)) == []  # A's replay runs: B stays paused
    fake.states = {}
    assert run(turns.due(sysd)) == [(a.past_unit, [b.live_unit])]  # it's over: B is back
    assert fake.calls[-1] == ["systemctl", "--no-block", "start", b.live_unit]
    assert turns.load() == []


def test_deleting_the_project_of_a_run_brings_back_the_mirrors_it_paused(pair):
    """A's replay paused B; A is deleted (its units turned off). Its unit is no
    project's now — systemctl isn't asked about it — and B must still come back."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    fake.states = {a.past_unit: "active"}
    run(turns.due(sysd))  # the replay is seen running
    projects.delete_project(a.key)
    fake.states = {}
    assert run(turns.due(sysd)) == [(a.past_unit, [b.live_unit])]
    assert fake.calls[-1] == ["systemctl", "--no-block", "start", b.live_unit]
    assert turns.load() == []


def test_a_queued_start_is_not_mistaken_for_an_ended_one(pair):
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    fake.states = {}  # A's start is still queued: not yet seen running
    assert run(turns.due(sysd)) == []
    assert turns.load()


def test_a_replay_brings_its_own_mirror_back(pair):
    a, _ = pair
    fake = FakeSystemd({a.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    assert turns.load()[0]["resume"] == [a.live_unit]


def test_a_mirror_joins_another_mirror_on_its_session(pair):
    """One process per session mirrors every project on it that is on: B is
    restarted after A is on the boot list, so it reads A in — not stopped."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    projects.set_autostart(b.live_unit, True)
    run(turns.start(Systemd(runner=fake), Runtime(), a, a.live_unit))
    assert ["systemctl", "--no-block", "stop", b.live_unit] not in fake.calls
    controls = [c[2:] for c in fake.calls if c[:2] == ["systemctl", "--no-block"]]
    assert controls == [["reset-failed", a.live_unit], ["start", a.live_unit],
                        ["reset-failed", b.live_unit], ["restart", b.live_unit]]
    assert sorted(projects.autostart_units()) == sorted([a.live_unit, b.live_unit])
    assert turns.load() == []


def test_a_mirror_stops_the_runs_on_its_session(pair):
    """A run has the session to itself: a mirror started stops it."""
    a, b = pair
    fake = FakeSystemd({b.task_unit: "active"})
    run(turns.start(Systemd(runner=fake), Runtime(), a, a.live_unit))
    assert ["systemctl", "--no-block", "stop", b.task_unit] in fake.calls


def test_reload_restarts_the_other_mirrors_on_the_session(pair):
    """⏹ / delete / 👤 Аккаунт: the session's process reads again what it mirrors."""
    a, b = pair
    fake = FakeSystemd({a.live_unit: "active", b.live_unit: "active", b.past_unit: "active"})
    assert run(turns.reload(Systemd(runner=fake), a)) == [b.live_unit]
    controls = [c[2:] for c in fake.calls if c[:2] == ["systemctl", "--no-block"]]
    assert controls == [["reset-failed", b.live_unit], ["restart", b.live_unit]]


def test_a_run_started_over_another_takes_over_its_paused_mirrors(pair):
    """A's replay paused B; a task started meanwhile stops the replay. B must
    wait for the task — brought back when the replay stopped, B's start would
    kill the task (Conflicts=) or collide with it on the session."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    fake.states = {a.past_unit: "active"}
    run(turns.due(sysd))  # the replay is seen running
    run(turns.start(sysd, Runtime(), a, a.task_unit))  # stops the replay
    assert [(e["after"], e["resume"]) for e in turns.load()] == [(a.task_unit, [b.live_unit])]
    fake.states = {a.task_unit: "active"}
    assert run(turns.due(sysd)) == []  # the replay is over, the task runs: B stays paused
    fake.states = {}
    assert run(turns.due(sysd)) == [(a.task_unit, [b.live_unit])]


def test_a_mirror_started_over_a_run_brings_back_the_mirrors_paused_for_it(pair):
    """A's replay paused B; then A's mirror is started (it stops the replay):
    B comes back now, beside A — mirrors on one session run together."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    projects.set_autostart(b.live_unit, True)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    fake.states = {a.past_unit: "active"}
    run(turns.start(sysd, Runtime(), a, a.live_unit))
    assert ["systemctl", "--no-block", "stop", a.past_unit] in fake.calls
    assert ["systemctl", "--no-block", "start", b.live_unit] == fake.calls[-1]
    assert b.live_unit in projects.autostart_units()
    assert turns.load() == []


def test_a_failed_mirror_start_still_brings_back_the_mirrors_paused_for_the_run(pair):
    """A's replay paused B; A's mirror is started (it stops the replay) but
    systemctl fails on it. B's pause is already dropped from the file — the
    watcher won't bring B back: the start must, failed or not."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    run(turns.start(Systemd(runner=fake), Runtime(), a, a.past_unit))
    fake.states = {a.past_unit: "active"}

    async def failing(argv):
        if argv[2:] == ["start", a.live_unit]:
            return 1, "Access denied"
        return await fake(argv)

    with pytest.raises(SystemdError, match="Access denied"):
        run(turns.start(Systemd(runner=failing), Runtime(), a, a.live_unit))
    assert fake.calls[-1] == ["systemctl", "--no-block", "start", b.live_unit]
    assert turns.load() == []


def test_starting_the_paused_mirror_itself_forgets_its_pause(pair):
    """Regression: A's replay paused B; the admin starts B's mirror (it stops
    the replay). The pause was dropped in memory only — the file wasn't saved
    with nothing else to keep — so the watcher «brought B back» after the
    replay: a false notice, or B turned on again after the admin turned it off."""
    a, b = pair
    fake = FakeSystemd({b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))
    fake.states = {a.past_unit: "active"}
    run(turns.due(sysd))  # the replay is seen running
    run(turns.start(sysd, Runtime(), b, b.live_unit))
    assert turns.load() == []
    fake.states = {}
    assert run(turns.due(sysd)) == []


def test_nothing_to_pause_records_nothing(pair):
    a, _ = pair
    run(turns.start(Systemd(runner=FakeSystemd()), Runtime(), a, a.live_unit))
    assert turns.load() == []


def test_the_watch_loop_notifies_and_brings_paused_mirrors_back(pair, monkeypatch):
    """One round of the background loop: a replay that ended is reported with a
    button to its card, and the mirror paused for it is started again."""
    import asyncio

    from aiogram.methods import SendMessage

    from bot import watcher
    from tests._panel import ADMIN_ID, make_bot

    a, b = pair
    fake = FakeSystemd({b.live_unit: "active", a.past_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))  # pauses B
    bot, session = make_bot()
    rounds = []

    async def tick(_seconds):
        rounds.append(1)
        if len(rounds) == 1:
            fake.states = {}  # between the rounds the replay ends (and B is down)
            return
        raise asyncio.CancelledError

    monkeypatch.setattr(watcher.asyncio, "sleep", tick)
    with pytest.raises(asyncio.CancelledError):
        run(watcher.watch(bot, sysd, frozenset({ADMIN_ID})))
    texts = [m.text for m in session.of(SendMessage)]
    assert any("🅰️ Альфа · копирование истории: закончилось успешно" in t for t in texts)
    assert any(t.startswith("▶️ Снова запущено: 🅱️ Бета · зеркало") for t in texts)
    assert ["systemctl", "--no-block", "start", b.live_unit] in fake.calls


def test_a_deleted_projects_units_are_forgotten(pair):
    a, b = pair
    w = Watcher()
    w.step({(a, a.live_unit): _st("active"), (b, b.live_unit): _st("active")})
    w.forget_gone({a.live_unit})
    assert set(w._prev) == {a.live_unit}


def test_a_run_stopped_from_outside_is_not_reported_as_finished(pair):
    """systemd counts a SIGTERM stop (⏹, Conflicts=) as Result=success: the
    notice tells it by ExecMainCode/ExecMainStatus (killed, or the replay's 143)."""
    a, _ = pair
    w = Watcher()
    w.step({(a, a.task_unit): _st("active"), (a, a.past_unit): _st("active")})
    killed = parse_show(SHOW.format(active="inactive", sub="dead", result="success")
                        .replace("ExecMainCode=1", "ExecMainCode=2").replace("ExecMainStatus=0", "ExecMainStatus=15"))
    replay_stopped = parse_show(SHOW.format(active="inactive", sub="dead", result="success")
                                .replace("ExecMainStatus=0", "ExecMainStatus=143"))
    assert _texts(w.step({(a, a.task_unit): killed, (a, a.past_unit): replay_stopped})) == [
        "⏹ 🅰️ Альфа · инструмент: прервано, не закончив работу.",
        "⏹ 🅰️ Альфа · копирование истории: прервано, не закончив работу.",
    ]


def test_a_start_during_due_keeps_its_pause(pair):
    """Regression: due() read the file, waited on systemctl, then wrote its copy
    back — a pause start() saved meanwhile was lost, its mirror never back."""
    import asyncio
    import contextlib

    a, b = pair
    c = projects.create_project("Гамма", "🇬", "sessions/two.jsession")
    d = projects.create_project("Дельта", "🇩", "sessions/two.jsession")

    gate: list = []

    class Slow(FakeSystemd):
        async def __call__(self, argv):
            if gate and argv[:2] == ["systemctl", "show"] and a.past_unit in argv:
                # due()'s question is slow: answered once C's replay is started
                # (or after a while — with the lock, that start waits for due)
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(gate[0].wait(), 0.2)
            if gate and argv[-1] == c.past_unit and "start" in argv:
                gate[0].set()
            return await super().__call__(argv)

    fake = Slow({b.live_unit: "active", d.live_unit: "active"})
    sysd = Systemd(runner=fake)
    run(turns.start(sysd, Runtime(), a, a.past_unit))  # B paused for A's replay
    fake.states[a.past_unit] = "active"

    async def both():
        gate.append(asyncio.Event())
        await asyncio.gather(turns.due(sysd), turns.start(sysd, Runtime(), c, c.past_unit))

    run(both())
    assert sorted(e["after"] for e in turns.load()) == sorted([a.past_unit, c.past_unit])


def test_a_start_is_refused_while_systemctl_cant_say_whats_running(pair):
    """Regression: a failed `systemctl show` read as «nothing runs» — the start
    went ahead beside the mirror on the same session (it then died on the
    session lock) and nothing was paused or remembered."""
    from bot.systemd import SystemdError

    a, b = pair

    class Broken(FakeSystemd):
        async def __call__(self, argv):
            if argv[:2] == ["systemctl", "show"]:
                self.calls.append(list(argv))
                return 1, "Failed to connect to bus"
            return await super().__call__(argv)

    fake = Broken({b.live_unit: "active"})
    with pytest.raises(SystemdError):
        run(turns.start(Systemd(runner=fake), Runtime(), a, a.past_unit))
    assert not any(c[:3] == ["systemctl", "--no-block", "start"] for c in fake.calls)
