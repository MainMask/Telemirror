"""A7: clear_channels must only run whole-channel DeleteHistory on targets that
have no topic scoping in the config.

Pass 10: ``purge`` must sweep a channel's history once (not once per topic) and
route each message to the right topic.
"""

import types as _t

import pytest
from telethon.errors import ChannelPrivateError
from telethon.tl import types

from telemirror.directions import DirectionConfig
from telemirror.tasks import clear_channels
from telemirror.messagefilters import EmptyMessageFilter
from tests.conftest import run


def _cfg(topic=None):
    return DirectionConfig(
        disable_delete=False,
        disable_edit=False,
        filters=EmptyMessageFilter(),
        to_topic_id=topic,
    )


def test_channels_for_full_clear_excludes_topic_scoped():
    src1, src2, src3 = -1001, -1002, -1003
    whole, topic_only, mixed = -9001, -9002, -9003
    mapping = {
        src1: {whole: [_cfg(topic=None)]},
        src2: {topic_only: [_cfg(topic=3), _cfg(topic=5)]},
        src3: {mixed: [_cfg(topic=3), _cfg(topic=None)]},
    }
    targets = clear_channels.collect_targets(mapping)
    full = set(clear_channels.channels_for_full_clear(targets))
    assert full == {whole, mixed}


def _msg(mid, topic):
    reply_to = None
    if topic != 1:
        reply_to = _t.SimpleNamespace(
            forum_topic=True, reply_to_top_id=topic, reply_to_msg_id=topic
        )
    return _t.SimpleNamespace(id=mid, action=None, reply_to=reply_to)


class _FakeClient:
    def __init__(self, messages):
        self._messages = messages
        self.iter_calls = 0
        self.deleted: list = []
        self.private = False  # access lost: every delete refused

    def is_connected(self):
        return True

    async def connect(self):
        pass

    def iter_messages(self, channel_id):
        self.iter_calls += 1

        async def _gen():
            for m in self._messages:
                yield m

        return _gen()

    async def delete_messages(self, channel_id, ids):
        if self.private:
            raise ChannelPrivateError(None)
        self.deleted.extend(ids)
        return [types.messages.AffectedMessages(pts=1, pts_count=len(ids))]


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch):
    import telemirror.tasks._common as common

    async def _noop(*_a, **_kw):
        pass

    monkeypatch.setattr(common.asyncio, "sleep", _noop)


def test_purge_sweeps_history_once_and_routes_by_topic():
    msgs = [_msg(1, 1), _msg(2, 7), _msg(3, 9), _msg(4, 7), _msg(5, 1)]
    client = _FakeClient(msgs)

    import logging

    deleted_count = run(
        clear_channels.purge(client, -100, {7, 9}, False, logging.getLogger("t"))
    )

    assert client.iter_calls == 1  # one pass for both topics, not one per topic
    assert sorted(client.deleted) == [2, 3, 4]  # topics 7 and 9 only
    assert deleted_count == 3


def test_purge_without_access_fails_rather_than_counting():
    """Regression: a delete refused for lost access counted as done — the
    channel was then reset in the DB as cleared while its posts stayed."""
    import logging

    client = _FakeClient([_msg(2, 7)])
    client.private = True
    with pytest.raises(RuntimeError, match="no access"):
        run(clear_channels.purge(client, -100, {7}, False, logging.getLogger("t")))


def test_run_only_resets_db_state_for_successfully_cleared_channels(monkeypatch):
    """A purge failure on one channel must not wipe its checkpoint/binding_id —
    otherwise a later past_mode/live run thinks that channel is clean and
    re-mirrors everything into content that was never actually deleted."""
    import contextlib
    import logging

    good, bad = -9001, -9002
    mapping = {-1001: {good: [_cfg(topic=None)], bad: [_cfg(topic=None)]}}
    monkeypatch.setattr(clear_channels, "CHAT_MAPPING", mapping)
    monkeypatch.setattr(clear_channels, "channels_for_full_clear", lambda targets: [])

    async def fake_purge(client, channel_id, tids, dry_run, logger):
        if channel_id == bad:
            raise RuntimeError("boom")
        return 5

    reset_calls = []

    async def fake_reset_db_state(cleared_targets, dry_run, logger):
        reset_calls.append(dict(cleared_targets))

    @contextlib.asynccontextmanager
    async def fake_open_account(logger, **kw):
        yield (object(), object())

    monkeypatch.setattr(clear_channels, "purge", fake_purge)
    monkeypatch.setattr(clear_channels, "_reset_db_state", fake_reset_db_state)
    monkeypatch.setattr(clear_channels, "open_account", fake_open_account)

    # dry_run=True: purge() still runs (and can still fail) without the
    # interactive y/N confirmation prompt blocking the test on stdin.
    run(clear_channels._run(logging.getLogger("t"), True))

    assert reset_calls == [{good: {None}}]


@pytest.mark.parametrize("cleared_target, expect_reset", [(-9101, True), (-9102, False)])
def test_reset_db_state_resets_broadcast_sync_only_for_broadcast_targets(
    monkeypatch, cleared_target, expect_reset
):
    """Wiping a broadcast target's binding_id rows alone leaves every admin post
    marked synced in broadcast_sync, so the next startup sync would never send
    them back — reset broadcast_sync too, but only when a cleared channel is
    actually one of the broadcast channel's targets."""
    import logging

    from telemirror.storage import InMemoryDatabase, MirrorMessage

    bc, bc_target, other_target = -1009, -9101, -9102
    mapping = {bc: {bc_target: [_cfg()]}, -1001: {other_target: [_cfg()]}}
    monkeypatch.setattr(clear_channels, "CHAT_MAPPING", mapping)
    monkeypatch.setattr(clear_channels, "BROADCAST_CHANNEL", bc)
    monkeypatch.setattr(clear_channels, "DB_URL", "postgres://test")

    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(1, bc, 501, bc_target)]))
    run(db.set_broadcast_sync(bc, {1: None}))
    run(db.set_broadcast_sync(bc, {2: 1700000000}))

    async def fake_open(**kw):
        return db

    class _FakePostgres:
        def __new__(cls, **kw):
            return fake_open(**kw)

    monkeypatch.setattr(clear_channels, "PostgresDatabase", _FakePostgres)

    run(clear_channels._reset_db_state(
        {cleared_target: {None}}, False, logging.getLogger("t")
    ))

    remaining = run(db.get_broadcast_sync(bc))
    assert remaining == ({} if expect_reset else {1: None, 2: 1700000000})


def test_reset_db_state_forgets_the_cleared_channels_dedup_memory(monkeypatch):
    """Their copies are gone: a post remembered there (dedup_hours) mustn't be
    skipped as a repeat any more — another project's memory there stays."""
    import logging
    import time

    from telemirror.storage import InMemoryDatabase

    src, other_src, cleared, kept = -1001, -1005, -9001, -9002
    monkeypatch.setattr(clear_channels, "CHAT_MAPPING", {src: {cleared: [_cfg()], kept: [_cfg()]}})
    monkeypatch.setattr(clear_channels, "BROADCAST_CHANNEL", None)
    monkeypatch.setattr(clear_channels, "DB_URL", "postgres://test")
    db = run(InMemoryDatabase())
    now = int(time.time())
    for target, source in ((cleared, src), (kept, src), (cleared, other_src)):
        run(db.remember_fingerprint(target, None, f"fp{source}", source, [1], now))

    async def fake_open(**kw):
        return db

    class _FakePostgres:
        def __new__(cls, **kw):
            return fake_open(**kw)

    monkeypatch.setattr(clear_channels, "PostgresDatabase", _FakePostgres)
    run(clear_channels._reset_db_state({cleared: {None}}, False, logging.getLogger("t")))

    def seen(target, source):
        return run(db.seen_fingerprint(target, None, f"fp{source}", now - 60, -1, [99]))

    assert not seen(cleared, src)  # this project's memory there is gone
    assert seen(kept, src)
    assert seen(cleared, other_src)  # another project's stays


@pytest.mark.parametrize("assume_yes, answer, purged", [(True, None, True), (False, "n", False)])
def test_yes_skips_the_prompt_without_it_a_no_cancels(monkeypatch, assume_yes, answer, purged):
    import contextlib
    import logging

    monkeypatch.setattr(clear_channels, "CHAT_MAPPING", {-1001: {-9001: [_cfg(topic=3)]}})
    prompts = []

    def fake_input(*a):
        if answer is None:
            raise AssertionError("--yes must not prompt")
        prompts.append(a)
        return answer

    calls = []

    async def fake_purge(client, channel_id, tids, dry_run, logger):
        calls.append(channel_id)
        return 1

    async def fake_reset_db_state(cleared_targets, dry_run, logger):
        pass

    @contextlib.asynccontextmanager
    async def fake_open_account(logger, **kw):
        yield (object(), object())

    monkeypatch.setattr("builtins.input", fake_input)
    monkeypatch.setattr(clear_channels, "purge", fake_purge)
    monkeypatch.setattr(clear_channels, "_reset_db_state", fake_reset_db_state)
    monkeypatch.setattr(clear_channels, "open_account", fake_open_account)

    run(clear_channels._run(logging.getLogger("t"), False, assume_yes))

    assert (calls == [-9001]) is purged
    assert len(prompts) == (0 if assume_yes else 1)
