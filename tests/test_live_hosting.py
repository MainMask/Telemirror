"""Several projects on one session, in one live process (``telemirror.live``):
the host mirrors every project on the session that is turned on; the others'
processes wait for the session; the panel finds the host by its lock."""

import asyncio
import fcntl
import json
import logging
import os

import pytest

import telemirror.mirroring as mirroring
from bot import status
from telemirror import failed, live, projects
from telemirror.directions import DirectionConfig
from telemirror.messagefilters import EmptyMessageFilter
from telemirror.mirroring import Mirroring
from telemirror.misc import session_lock
from telemirror.sink import LiveSink
from telemirror.storage import InMemoryDatabase
from tests.conftest import make_message, run
from tests.test_mirror_shutdown import _Client

A_SRC, A_DST, B_SRC, B_DST = -1001, -1002, -1003, -1004


@pytest.fixture
def session_pdir(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path / "projects")
    monkeypatch.setattr(projects, "REPO_DIR", tmp_path)
    session = tmp_path / "one.jsession"
    session.write_text(json.dumps({"auth_key": "test", "application": {"api_id": 1, "api_hash": "h"}}))

    def make(name, config, on=True, session_file=session):
        p = projects.create_project(name, "📁", str(session_file))
        p.config_path.write_text(config, encoding="utf-8")
        if on:
            projects.set_autostart(p.live_unit, True)
        return p

    return make


def _one(src, dst):
    return f"directions:\n  - from: [{src}]\n    to: [{dst}]\n"


def test_the_host_mirrors_the_turned_on_projects_on_its_session(session_pdir, tmp_path):
    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    session_pdir("Выкл", _one(-1005, -1006), on=False)
    other = tmp_path / "two.jsession"
    other.write_text((tmp_path / "one.jsession").read_text())
    session_pdir("Чужой", _one(-1007, -1008), session_file=other)
    mapping, _ = live._mirror_of(a.key)
    hosted = live.hosted(a.key, mapping, logging.getLogger("test.hosting"))
    assert [(key, sorted(m)) for key, m, _ in hosted] == [(b.key, [B_SRC])]
    assert os.environ["TELEMIRROR_PROJECT"] == "test"  # put back


def test_a_broken_project_is_left_out_an_overlapping_pair_only(session_pdir, caplog, monkeypatch):
    told = []

    class Notifier:
        def __init__(self, key):
            self.key = key

        def send_sync(self, body):
            told.append((self.key, body))

    monkeypatch.setattr(live.BotNotifier, "from_env", lambda key, kind: Notifier(key))
    monkeypatch.setattr(live, "_notices", [])  # this test's threads only
    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    broken = session_pdir("Битый", "directions: 5\n")
    twin = session_pdir("Двойник", _one(A_SRC, A_DST) + "  - from: [-1009]\n    to: [-1010]\n")
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    mapping, _ = live._mirror_of(a.key)
    with caplog.at_level(logging.ERROR):
        hosted = live.hosted(a.key, mapping, logging.getLogger("test.hosting"))
    assert [(key, sorted(m)) for key, m, _ in hosted] == [(b.key, [B_SRC]), (twin.key, [-1009])]
    assert "«Битый» is not mirrored: its config is broken" in caplog.text
    assert f"«Двойник» is not mirrored — {A_SRC} → {A_DST}" in caplog.text
    # told before the mirror's notices are set up, each under its own project
    live._join_notices()  # sent in the background
    assert sorted(key for key, _ in told) == sorted([broken.key, twin.key])


def test_the_panel_refuses_a_pair_another_project_on_the_session_copies(session_pdir, tmp_path):
    from bot.configparse import ConfigError
    from bot.configstore import ConfigStore

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    other = tmp_path / "two.jsession"
    other.write_text((tmp_path / "one.jsession").read_text())
    session_pdir("Чужой", _one(A_SRC, A_DST), session_file=other)  # another account: no matter

    async def valid(project, text):
        return None

    store = ConfigStore(validator=valid)
    with pytest.raises(ConfigError) as e:
        run(store.replace_text(b, _one(A_SRC, f"'{A_DST}#3'")))  # another topic of the same pair
    assert e.value.code == "shared_pair" and f"{A_SRC} → {A_DST} · 📁 Альфа" in e.value.detail
    assert b.config_path.read_text() == _one(B_SRC, B_DST)  # untouched
    run(store.replace_text(b, _one(A_SRC, -1011)))  # the same source, another target: fine
    assert a.config_path.read_text() == _one(A_SRC, A_DST)


def test_a_waiting_mirror_takes_the_session_once_it_is_free(tmp_path, monkeypatch):
    session = str(tmp_path / "s.jsession")
    holder = os.open(f"{session}.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)  # the host, another process

    class _Runner:
        cleaned = False

        async def cleanup(self):
            self.cleaned = True

    runner = _Runner()

    async def serve(host, port):
        return runner

    monkeypatch.setattr(live, "serve_health_endpoint", serve)
    monkeypatch.setattr(live, "WAIT_TURN_SEC", 0.01)

    async def scenario():
        waiting = asyncio.create_task(
            live.wait_turn(session, "telemirror@b.service", "127.0.0.1", 0, logging.getLogger("test.hosting")))
        await asyncio.sleep(0.05)
        assert not waiting.done()  # the host still holds it
        os.close(holder)  # the host stops
        await asyncio.wait_for(waiting, 1)

    try:
        run(scenario())
        assert runner.cleaned
        assert "telemirror@b.service" in open(f"{session}.lock").read()
    finally:
        os.close(session_lock._held.pop(f"{session}.lock"))


def test_the_panel_finds_the_host_by_the_lock(session_pdir, tmp_path):
    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    lock = tmp_path / "one.jsession.lock"
    assert status.host_of(b) == b  # no lock yet: itself
    lock.write_text(f"pid 1 {a.live_unit}: python -m telemirror.live")
    assert status.host_of(b) == a
    lock.write_text("pid 1: python -m telemirror.past")
    assert status.host_of(b) == b


def _cfg(**kw):
    return DirectionConfig(disable_delete=False, disable_edit=False, filters=EmptyMessageFilter(), **kw)


def test_one_client_mirrors_each_project_with_its_own_sink(tmp_path, monkeypatch):
    """Each hosted project: its handlers, its not-copied list; the account's
    private messages are told once; one connection, closed once."""
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    sending = asyncio.Event()

    async def send(client, entity, message, **kw):
        sending.set()
        await asyncio.Event().wait()  # still sending when the stop comes

    monkeypatch.setattr(mirroring, "send_message", send)
    database = run(InMemoryDatabase())

    class _Notifier:
        async def send(self, body, markup=None):
            return True

    def mirror(key, src, dst, others=()):
        return Mirroring(chat_mapping={src: {dst: [_cfg()]}}, database=database, client=object(),
                         logger=logging.getLogger(f"test.hosting.{key}"), notifier=_Notifier(),
                         sink=LiveSink(key, None, {src: {dst: []}}), others=others)

    b = mirror("b", B_SRC, B_DST)
    a = mirror("a", A_SRC, A_DST, others=[b])
    handlers = []

    class _Recording(_Client):
        def add_event_handler(self, callback, event=None):
            handlers.append(callback.__name__)

    async def session(client):
        for m, src in ((a, A_SRC), (b, B_SRC)):
            client.tasks.add(asyncio.create_task(m._processor.new_message(src, make_message("x"), f"l{src}")))
        await sending.wait()
        await asyncio.sleep(0)
        raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        run(a._Mirroring__connect_client(_Recording(session)))
    assert handlers.count("on_new_message") == 2
    assert handlers.count("on_private_message") == 1
    assert [e["link"] for e in failed.load("a")] == [f"l{A_SRC}"]
    assert [e["link"] for e in failed.load("b")] == [f"l{B_SRC}"]
    assert not any(isinstance(h, mirroring.NoticeLogHandler) for h in logging.getLogger("test.hosting.b").handlers)


def test_a_hosted_projects_drip_is_read_in_the_hosts_journal(session_pdir, tmp_path):
    from bot.routers import _units
    from bot.systemd import Systemd
    from tests._panel import FakeSystemd

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    (tmp_path / "one.jsession.lock").write_text(f"pid 1 {a.live_unit}: python -m telemirror.live")
    fake = FakeSystemd({a.live_unit: "active", b.live_unit: "active"})
    sysd = Systemd(runner=fake)
    st = run(status.unit_state(sysd, b.live_unit))
    run(_units.last_progress(sysd, b.live_unit, st, b))
    (call,) = [c for c in fake.calls if c[0] == "journalctl"]
    assert call[call.index("-u") + 1] == a.live_unit
    assert f"(telemirror|past_mode)@{b.key}: " in call[call.index("--grep") + 1]
    run(_units.last_progress(sysd, a.live_unit, st, a))  # the host's own: no tag
    assert "(telemirror|past_mode): " in fake.calls[-1][fake.calls[-1].index("--grep") + 1]


def test_a_hosted_projects_journal_is_its_lines_in_the_hosts(session_pdir):
    from bot.routers import _units
    from bot.systemd import Systemd
    from tests._panel import FakeSystemd

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    fake = FakeSystemd({a.live_unit: "active"})
    text = run(_units.hosted_journal_text(Systemd(runner=fake), b, a))
    (call,) = [c for c in fake.calls if c[0] == "journalctl"]
    assert call[call.index("-u") + 1] == a.live_unit
    assert call[call.index("--grep") + 1] == rf"\]:(telemirror|past_mode)@{b.key}: "
    assert "общего процесса аккаунта (📁 Альфа)" in text


# --- catch-up: the posts from while the mirror was down -----------------------

class _History(_Client):
    """A client whose sources have ``posts`` ({chat: [message]}); ``fail``: chats that raise."""

    def __init__(self, live, posts, fail=()):
        super().__init__(live)
        self.posts, self.fail, self.asked = posts, set(fail), []

    async def get_messages(self, chat, limit=None, **kw):
        if chat in self.fail:
            raise ValueError("gone")
        return self.posts.get(chat, [])[-1:]

    async def iter_messages(self, chat, offset_date=None, reverse=False, min_id=0, max_id=0):
        assert reverse  # oldest first, from offset_date on: Telethon's otherwise reads back from it
        self.asked.append((chat, offset_date))
        for m in self.posts.get(chat, []):
            if m.date >= offset_date and min_id < m.id < max_id:
                yield m


def _post(mid, chat, at):
    from datetime import datetime, timezone
    m = make_message(f"post {mid}", channel_id=-chat - 1000000000000)
    m.id, m.date = mid, datetime.fromtimestamp(at, timezone.utc)
    return m


def test_a_start_copies_what_the_sources_got_while_down(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    now = time.time()
    src2 = A_SRC - 1
    new = -1098  # a direction added while it was down: nothing to catch up
    projects.write_json(projects.live_seen_path("a"),  # down for 10 min
                        {str(A_SRC): now - 600, str(src2): now - 600, "-1099": now - 600})
    posts = {A_SRC: [_post(1, A_SRC, now - 3600), _post(2, A_SRC, now - 300)],  # 1: before it went down
             src2: [_post(7, src2, now - 60)], new: [_post(9, new, now - 60)]}
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}, src2: {A_DST: [_cfg()]}, -1099: {A_DST: [_cfg()]},
                                     new: {A_DST: [_cfg()]}},
                       database=run(InMemoryDatabase()), client=object(),
                       logger=logging.getLogger("test.catchup"), sink=LiveSink("a", None, {}))
    copied = []

    async def new_message(chat, message, link):
        copied.append((chat, message.id))

    monkeypatch.setattr(mirror._processor, "new_message", new_message)

    async def live(client):
        for _ in range(50):
            await asyncio.sleep(0)
        raise asyncio.CancelledError

    client = _History(live, posts, fail={-1099})
    with pytest.raises(asyncio.CancelledError):
        run(mirror._Mirroring__connect_client(client))
    assert copied == [(A_SRC, 2), (src2, 7)]  # -1099 failed: the others went on
    seen = projects.load_live_seen("a")
    assert seen[-1099] == now - 600  # its posts: caught up at the next start
    assert min(seen[A_SRC], seen[src2], seen[new]) >= now  # the others: seen up till its stop


def test_comments_are_caught_up_after_their_channel(tmp_path, monkeypatch):
    """The comments' group first in the config, as a source of another direction:
    its comments wait for the channel's posts."""
    import time
    now = time.time()
    mirror = Mirroring(chat_mapping={B_SRC: {B_DST: [_cfg(comments_of=A_SRC)]}, A_SRC: {A_DST: [_cfg()]}},
                       database=run(InMemoryDatabase()), client=object(),
                       logger=logging.getLogger("test.catchup"), sink=LiveSink("a", None, {}))
    mirror._seen_at, mirror._behind = {A_SRC: now - 600, B_SRC: now - 600}, {A_SRC, B_SRC}
    mirror._processor.catching_up = {A_SRC, B_SRC}
    copied = []

    async def new_message(chat, message, link):
        copied.append((chat, set(mirror._processor.catching_up)))

    monkeypatch.setattr(mirror._processor, "new_message", new_message)
    run(mirror._catch_up(_History(None, {s: [_post(1, s, now - 60)] for s in (A_SRC, B_SRC)})))
    assert copied == [(A_SRC, {A_SRC, B_SRC}), (B_SRC, {B_SRC})]
    assert not mirror._processor.catching_up


def test_a_sources_seen_time_moves_once_it_is_caught_up_and_connected(tmp_path, monkeypatch):
    import time
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    then = time.time() - 600
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}, B_SRC: {B_DST: [_cfg()]}},
                       database=run(InMemoryDatabase()), client=object(),
                       logger=logging.getLogger("test.catchup"), sink=LiveSink("a", None, {}))
    mirror._seen_at, mirror._behind = {A_SRC: then, B_SRC: then}, {A_SRC, B_SRC}
    client = _History(None, {A_SRC: [], B_SRC: []}, fail={B_SRC})
    client._connected = True
    run(mirror._catch_up(client))
    mirror._seen(client)
    seen = projects.load_live_seen("a")
    assert seen[A_SRC] > then and seen[B_SRC] == then  # B_SRC failed: still behind
    client.reconnecting = True  # is_connected() still True: Telethon reconnects
    mirror._behind.clear()
    mirror._seen(client)  # an outage: its posts are the next start's
    assert projects.load_live_seen("a") == seen


def test_a_seen_file_that_cant_be_written_doesnt_stop_the_mirror(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"), sink=LiveSink("a", None, {}))

    def full(path, data):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(mirroring, "write_json", full)
    with caplog.at_level(logging.ERROR):
        client = _History(None, {})
        client._connected = True
        mirror._seen(client)
    assert "Could not save when the mirror was last up" in caplog.text



def test_a_catch_up_goes_back_a_week_at_most(monkeypatch):
    import time
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))
    client = _History(None, {A_SRC: [_post(1, A_SRC, time.time())]})

    async def new_message(chat, message, link):
        pass

    monkeypatch.setattr(mirror._processor, "new_message", new_message)
    mirror._seen_at, mirror._behind = {A_SRC: 0}, {A_SRC}  # down for weeks
    run(mirror._catch_up(client))
    ((_, start),) = client.asked
    assert time.time() - start.timestamp() == pytest.approx(7 * 24 * 3600, abs=5)


def test_a_first_start_catches_nothing_up(tmp_path, monkeypatch):
    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"), sink=LiveSink("a", None, {}))

    async def live(client):
        raise asyncio.CancelledError

    client = _History(live, {A_SRC: [_post(1, A_SRC, 0)]})
    with pytest.raises(asyncio.CancelledError):
        run(mirror._Mirroring__connect_client(client))
    assert client.asked == []


def test_a_pair_shared_already_doesnt_block_other_edits(session_pdir):
    from bot.configparse import ConfigError
    from bot.configstore import ConfigStore

    session_pdir("Альфа", _one(A_SRC, A_DST) + _one(B_SRC, B_DST)[len("directions:\n"):])
    b = session_pdir("Бета", _one(A_SRC, A_DST) + _one(B_SRC, B_DST)[len("directions:\n"):])  # from before

    async def valid(project, text):
        return None

    store = ConfigStore(validator=valid)
    run(store.replace_text(b, _one(B_SRC, B_DST)))  # one overlap off, one still there: saved
    assert b.config_path.read_text() == _one(B_SRC, B_DST)
    with pytest.raises(ConfigError):  # the one taken off: back in only as a new overlap
        run(store.restore_backup(b))


def test_a_hosted_projects_changes_are_applied_by_its_hosts_start(session_pdir, monkeypatch):
    from bot.systemd import UnitState

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    own = UnitState("active", "running", "success", 100, 0, None, "x")
    hosts = UnitState("active", "running", "success", 200, 0, None, "y")

    async def unit_state(sysd, unit):
        assert unit == a.live_unit
        return hosts

    monkeypatch.setattr(status, "unit_state", unit_state)
    monkeypatch.setattr(status, "host_of", lambda p: a)
    assert run(status.mirror_run(None, b, own)) is hosts
    assert run(status.mirror_run(None, a, own)) is own  # its own process


def test_a_mirror_that_took_the_session_over_has_the_changes_saved_while_it_waited(session_pdir, tmp_path,
                                                                                   monkeypatch):
    """B waited for the session since 100 (systemd's start: its READY=1 while
    waiting), a config saved at 150; at 300 it took the session over — started
    over in place, reading every config then. Its run is since 300, not 100: no
    false «Изменения ещё не применены», for B nor for A hosted by it."""
    from bot.systemd import UnitState

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    waited = UnitState("active", "running", "success", 100, 0, None, "x")

    async def unit_state(sysd, unit):
        assert unit == b.live_unit
        return waited

    monkeypatch.setattr(status, "unit_state", unit_state)
    lock = tmp_path / "one.jsession.lock"
    lock.write_text(f"pid 1 {b.live_unit}: python -m telemirror.live")
    os.utime(lock, (300, 300))
    assert run(status.mirror_run(None, b, waited)).since == 300
    assert run(status.mirror_run(None, a, waited)).since == 300  # A's own unit waits: B hosts it
    lock.write_text("pid 1: python -m telemirror.past")  # no live mirror holds it: systemd's
    os.utime(lock, (300, 300))
    assert run(status.mirror_run(None, b, waited)) is waited


def test_a_host_has_the_changes_saved_after_it_read_its_config(session_pdir, tmp_path, monkeypatch):
    """B read its config at 250, then waited for the session till 300 (up to
    WAIT_SEC): a save of B's config at 280 isn't in its run — «not applied yet».
    A, hosted by B, is read after the lock: its since is the lock's, 300."""
    from bot.systemd import UnitState

    a = session_pdir("Альфа", _one(A_SRC, A_DST))
    b = session_pdir("Бета", _one(B_SRC, B_DST))
    run_ = UnitState("active", "running", "success", 310, 0, None, "x")

    async def unit_state(sysd, unit):
        return run_

    monkeypatch.setattr(status, "unit_state", unit_state)
    lock = tmp_path / "one.jsession.lock"
    lock.write_text(f"pid 1 {b.live_unit} config-read 250: python -m telemirror.live")
    os.utime(lock, (300, 300))
    assert run(status.mirror_run(None, b, run_)).since == 250
    assert run(status.mirror_run(None, a, run_)).since == 300


def test_a_hosted_projects_drip_shares_the_accounts_pace(monkeypatch):
    """Every drip in the process — one per account — at one ``AccountPace``:
    a hosted project's too, not a pace of its own."""
    from telemirror import past
    from telemirror.directions import PastModeConfig

    got = []

    async def drip_history(client, database, logger, live=None, **kw):
        got.append(kw["account"])

    monkeypatch.setattr(past, "drip_history", drip_history)
    drip = DirectionConfig(disable_delete=False, disable_edit=False, filters=EmptyMessageFilter(),
                           past_mode=PastModeConfig(drip_interval=60, full_history=True))
    account = past.AccountPace()
    hosted = live._hosted_mirroring(("b", {B_SRC: {B_DST: [drip]}}, None), run(InMemoryDatabase()),
                                    object(), "INFO", account)
    run(hosted._history(object(), None))
    assert got == [account]


def test_a_mirror_edits_and_deletes_only_its_own_copies():
    from types import SimpleNamespace

    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.own"))
    mine, theirs = SimpleNamespace(mirror_channel=A_DST), SimpleNamespace(mirror_channel=B_DST)
    # B_DST: another project on the account copies A_SRC there too
    assert mirror._processor._own(A_SRC, [mine, theirs]) == [mine]
    assert mirror._processor._own(B_SRC, [mine]) == []


def test_a_catch_up_waits_out_a_flood_and_goes_on_from_the_post_it_stopped_at(tmp_path, monkeypatch):
    import time
    from telethon import errors

    monkeypatch.setattr(projects, "PROJECTS_DIR", tmp_path)
    (tmp_path / "a").mkdir()
    sink = LiveSink("a", None, {A_SRC: {A_DST: []}})
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"), sink=sink)
    mirror._seen_at, mirror._behind = {A_SRC: time.time() - 600}, {A_SRC}
    client = _History(None, {A_SRC: [_post(1, A_SRC, time.time() - 120), _post(2, A_SRC, time.time() - 60)]})
    sent = []

    async def fan_out(chat_id, source, link, fp, *, album):
        sent.append(source[0].id)
        if sent == [1, 2]:
            raise errors.FloodWaitError(request=None, capture=0)

    monkeypatch.setattr(mirror._processor, "_fan_out", fan_out)
    run(mirror._catch_up(client))
    assert sent == [1, 2, 2] and not mirror._behind  # post 1 not again
    assert not sink.failed.entries and sink._unnoticed == 0  # the flood: not a failure



def test_a_live_update_waits_for_the_catch_ups_fan_out_of_the_same_post(monkeypatch):
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))
    processor = mirror._processor
    order = []

    async def fan_out(chat_id, source, link, fp, *, album):
        order.append(("start", link))
        await asyncio.sleep(0.01)
        order.append(("end", link))

    monkeypatch.setattr(processor, "_fan_out", fan_out)
    message = make_message("post", channel_id=-A_SRC - 1000000000000)

    async def scenario():
        await asyncio.gather(processor.new_message(A_SRC, message, "catch-up"),
                             processor.new_message(A_SRC, message, "live"))

    run(scenario())
    assert order == [("start", "catch-up"), ("end", "catch-up"), ("start", "live"), ("end", "live")]


def test_a_delete_waits_for_its_own_album_while_another_projects_copies_are_in(monkeypatch):
    from telemirror.storage import MirrorMessage

    monkeypatch.setattr(mirroring, "_ALBUM_EVENT_GRACE_SEC", 0)
    database = run(InMemoryDatabase())
    # B_DST: another project on the account copied it; this one's album isn't in yet
    run(database.insert_batch([MirrorMessage(1, A_SRC, 10, B_DST)]))
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=database,
                       client=object(), logger=logging.getLogger("test.own"))
    reads = []
    read = database.get_messages_batch

    async def counted(ids, chat):
        reads.append(chat)
        return await read(ids, chat)

    monkeypatch.setattr(database, "get_messages_batch", counted)
    run(mirror._processor.delete_message(A_SRC, [1]))
    assert len(reads) == 2  # read again after the album's grace


def test_an_edit_waits_for_its_own_album_while_another_projects_copies_are_in(monkeypatch):
    from datetime import datetime, timezone

    from telemirror.storage import MirrorMessage

    monkeypatch.setattr(mirroring, "_ALBUM_EVENT_GRACE_SEC", 0)
    database = run(InMemoryDatabase())
    # B_DST: another project on the account copied it; this one's album isn't in yet
    run(database.insert_batch([MirrorMessage(1, A_SRC, 10, B_DST)]))
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=database,
                       client=object(), logger=logging.getLogger("test.own"))
    reads = []
    read = database.get_messages

    async def counted(mid, chat):
        reads.append(chat)
        return await read(mid, chat)

    monkeypatch.setattr(database, "get_messages", counted)
    message = make_message("edited", channel_id=-A_SRC - 1000000000000)
    message.grouped_id, message.date = 77, datetime.now(timezone.utc)  # an album's, just posted
    run(mirror._processor.edit_message(A_SRC, message, "link"))
    assert len(reads) == 2  # read again after the album's grace


def test_a_catch_up_reads_an_album_coming_in_once_it_is_whole(monkeypatch):
    import time

    monkeypatch.setattr(mirroring, "_ALBUM_EVENT_GRACE_SEC", 0)
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))
    mirror._seen_at, mirror._behind = {A_SRC: time.time() - 600}, {A_SRC}
    first, second = _post(10, A_SRC, time.time()), _post(11, A_SRC, time.time())
    first.grouped_id = second.grouped_id = 5
    client = _History(None, {A_SRC: [first]})
    newest = client.get_messages

    async def get_messages(chat, limit=None, **kw):
        found = await newest(chat, limit, **kw)
        client.posts[A_SRC] = [first, second]  # the album's second item comes in meanwhile
        return found

    client.get_messages = get_messages
    albums = []

    async def new_album(chat, album, link):
        albums.append([m.id for m in album])

    monkeypatch.setattr(mirror._processor, "new_album", new_album)
    run(mirror._catch_up(client))
    assert albums == [[10, 11]]


def test_a_catch_up_doesnt_wait_on_an_old_album(monkeypatch):
    import time

    monkeypatch.setattr(mirroring, "_ALBUM_EVENT_GRACE_SEC", 100)  # would time out below
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))
    mirror._seen_at, mirror._behind = {A_SRC: time.time() - 600}, {A_SRC}
    old = _post(10, A_SRC, time.time() - 3600)  # posted before the outage: nothing to catch up
    old.grouped_id = 5
    run(asyncio.wait_for(mirror._catch_up(_History(None, {A_SRC: [old]})), 1))
    assert not mirror._behind


def test_a_catch_up_puts_the_flood_flag_back(monkeypatch):
    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}}, database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))

    mirror._seen_at, mirror._behind = {A_SRC: 0.0}, {A_SRC}

    class _Stopped(_History):
        async def get_messages(self, chat, limit=None, **kw):
            raise asyncio.CancelledError  # the mirror stops mid catch-up

    async def scenario():
        with pytest.raises(asyncio.CancelledError):
            await mirror._catch_up(_Stopped(None, {}))
        return mirroring._floods_retried.get()

    assert run(scenario()) is False  # its caller's live posts: recorded as ever


def test_a_long_flood_doesnt_move_the_catch_up_window(monkeypatch):
    import time
    from telethon import errors

    mirror = Mirroring(chat_mapping={A_SRC: {A_DST: [_cfg()]}, B_SRC: {B_DST: [_cfg()]}},
                       database=run(InMemoryDatabase()),
                       client=object(), logger=logging.getLogger("test.catchup"))
    # behind almost the most: an hour later, a window counted again would start after it —
    # A_SRC's own after its flood, B_SRC's after waiting for A_SRC's
    almost_the_most = time.time() - Mirroring.CATCH_UP_MAX_SEC + 60
    mirror._seen_at, mirror._behind = {A_SRC: almost_the_most, B_SRC: almost_the_most}, {A_SRC, B_SRC}
    client = _History(None, {A_SRC: [_post(1, A_SRC, time.time() - 60)], B_SRC: [_post(2, B_SRC, time.time() - 60)]})
    calls = []

    async def new_message(chat, message, link):
        calls.append(message.id)
        if len(calls) == 1:
            later = time.time() + 3600  # an hour's wait
            monkeypatch.setattr(time, "time", lambda: later)
            raise errors.FloodWaitError(request=None, capture=0)

    monkeypatch.setattr(mirror._processor, "new_message", new_message)
    run(mirror._catch_up(client))
    (_, first), (_, again), (b, b_start) = client.asked
    assert first == again == b_start and b == B_SRC  # the same windows after the wait
