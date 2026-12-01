"""P1+P2: startup broadcast sync must be idempotent (no edit-storm on restart)
and must not materialize the whole channel history."""

import datetime
import logging

from telethon.tl import types

from telemirror.mirroring import Mirroring
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import run

BC = -1001111111111
_PEER = 1111111111


def _msg(mid, edit_ts=None, grouped_id=None):
    return types.Message(
        id=mid,
        peer_id=types.PeerChannel(_PEER),
        message=f"m{mid}",
        edit_date=(
            datetime.datetime.fromtimestamp(edit_ts, datetime.timezone.utc)
            if edit_ts
            else None
        ),
        grouped_id=grouped_id,
    )


class FakeClient:
    """Serves messages as a streaming async iterator (never a list); by id,
    ``exists`` too (a post the history walk skipped)."""

    def __init__(self, messages, exists=()):
        self._messages = messages
        self._exists = {m.id: m for m in [*messages, *exists]}

    async def get_messages(self, entity, ids):
        return [self._exists.get(i) for i in ids]

    def iter_messages(self, entity, reverse=False):
        ordered = sorted(self._messages, key=lambda m: m.id, reverse=not reverse)

        async def gen():
            for m in ordered:
                yield m

        return gen()


class RecProcessor:
    def __init__(self):
        self.calls = []

    async def new_message(self, chat, msg, link):
        self.calls.append(("new", msg.id))

    async def new_album(self, chat, album, link):
        self.calls.append(("new_album", tuple(m.id for m in album)))

    async def edit_message(self, chat, msg, link):
        self.calls.append(("edit", msg.id))

    async def delete_message(self, chat, ids):
        self.calls.append(("delete", tuple(sorted(ids))))


def _mirroring(db, messages):
    m = Mirroring(
        chat_mapping={BC: {}},
        database=db,
        client=object(),
        logger=logging.getLogger("test"),
        broadcast_channel=BC,
    )
    m._processor = RecProcessor()
    return m, FakeClient(messages)


def _sync(db, messages):
    m, client = _mirroring(db, messages)
    run(m._sync_broadcast_channel(client))
    return m._processor.calls


def test_first_sync_sends_all_and_records():
    db = run(InMemoryDatabase())
    calls = _sync(db, [_msg(1), _msg(2), _msg(3)])
    assert calls == [("new", 1), ("new", 2), ("new", 3)]
    assert set(run(db.get_broadcast_sync(BC))) == {1, 2, 3}


def test_empty_broadcast_sync_is_not_seeded_from_existing_mirrors():
    # An empty `broadcast_sync` (e.g. reset by clear_channels) routes every
    # post through new_message, whose own per-target dedup skips targets that
    # still hold a mirror — seeding from `binding_id` here would instead mark
    # a post synced as soon as ANY target still has it, so a partially
    # cleared recipient would never get it back.
    db = run(InMemoryDatabase())
    run(
        db.insert_batch(
            [MirrorMessage(mid, BC, mid + 500, -1002222222222) for mid in (1, 2)]
        )
    )
    assert _sync(db, [_msg(1), _msg(2), _msg(3)]) == [
        ("new", 1), ("new", 2), ("new", 3),
    ]


def test_cleared_target_gets_broadcast_posts_back_other_target_is_skipped(monkeypatch):
    """clear_channels wiped target B (binding_id + broadcast_sync), target A
    was left alone: the next startup sync re-sends to B only."""
    import telemirror.mirroring as mirroring
    from telemirror.directions import DirectionConfig
    from telemirror.messagefilters import EmptyMessageFilter
    from telemirror.mirroring import EventProcessor

    tgt_a, tgt_b = -1002000000001, -1002000000002
    db = run(InMemoryDatabase(max_capacity=1000))
    run(db.insert_batch([MirrorMessage(mid, BC, mid + 500, tgt_a) for mid in (1, 2)]))

    sent = []

    async def fake_send_message(client, entity, message, **kw):
        sent.append((entity, message.id))
        return types.Message(id=900 + len(sent), peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    cfg = DirectionConfig(
        disable_delete=False, disable_edit=False, filters=EmptyMessageFilter()
    )
    m, client = _mirroring(db, [_msg(1), _msg(2)])
    m._processor = EventProcessor(
        chat_mapping={BC: {tgt_a: [cfg], tgt_b: [cfg]}},
        database=db,
        client=object(),
        logger=logging.getLogger("test"),
    )
    run(m._sync_broadcast_channel(client))

    assert sent == [(tgt_b, 1), (tgt_b, 2)]
    assert set(run(db.get_broadcast_sync(BC))) == {1, 2}


def test_restart_is_a_noop():
    db = run(InMemoryDatabase())
    _sync(db, [_msg(1), _msg(2)])
    assert _sync(db, [_msg(1), _msg(2)]) == []


def test_edit_only_when_edit_date_advances():
    db = run(InMemoryDatabase())
    _sync(db, [_msg(1, edit_ts=1000)])
    assert _sync(db, [_msg(1, edit_ts=1000)]) == []  # same edit ts
    assert _sync(db, [_msg(1, edit_ts=2000)]) == [("edit", 1)]  # newer


def test_new_message_after_previous_sync():
    db = run(InMemoryDatabase())
    _sync(db, [_msg(1), _msg(2)])
    assert _sync(db, [_msg(1), _msg(2), _msg(3)]) == [("new", 3)]


def test_deleted_source_message_is_removed():
    db = run(InMemoryDatabase())
    _sync(db, [_msg(1), _msg(2), _msg(3)])
    calls = _sync(db, [_msg(1), _msg(3)])
    assert ("delete", (2,)) in calls
    assert set(run(db.get_broadcast_sync(BC))) == {1, 3}


def test_albums_are_grouped():
    db = run(InMemoryDatabase())
    calls = _sync(db, [_msg(1, grouped_id=99), _msg(2, grouped_id=99), _msg(3)])
    assert ("new_album", (1, 2)) in calls
    assert ("new", 3) in calls


class _ConnectedClient:
    """Just enough of a TelegramClient for `Mirroring.__connect_client`'s happy
    path: already connected, authorized, no notifier/watchdog env set."""

    def is_connected(self):
        return True

    async def get_me(self):
        return type("Me", (), {"username": "tester"})()

    def add_event_handler(self, *a, **kw):
        pass

    async def run_until_disconnected(self):
        return

    async def disconnect(self):
        pass


def test_handlers_registered_before_broadcast_sync(monkeypatch):
    """A handler added only after `_sync_broadcast_channel` returns would miss
    any live update on ANY mirrored source channel that arrives during the
    (potentially long) sync — Telethon dispatches to whatever is registered at
    the moment an update arrives, it does not replay missed ones."""
    order = []

    class _StubHandlers:
        def __init__(self, **kw):
            order.append("handlers")

    async def _fake_sync(self, client):
        order.append("broadcast_sync")

    monkeypatch.setattr("telemirror.mirroring.EventHandlers", _StubHandlers)
    monkeypatch.setattr(Mirroring, "_sync_broadcast_channel", _fake_sync)

    db = run(InMemoryDatabase())
    client = _ConnectedClient()
    m = Mirroring(
        chat_mapping={BC: {}},
        database=db,
        client=client,
        logger=logging.getLogger("test"),
        broadcast_channel=BC,
    )
    run(m._Mirroring__connect_client(client))
    assert order == ["handlers", "broadcast_sync"]


def test_empty_sync_does_not_duplicate_into_uncleared_forum_with_legacy_rows(monkeypatch):
    """Posts sent to a forum before `mirror_topic_id` existed left one untagged
    `(channel, None, None)` row per topic. With `broadcast_sync` reset (by
    clear_channels) but this forum NOT cleared, each untagged row must count
    toward one topic config's skip — collapsing them into one key re-sent the
    post into every topic but one."""
    import telemirror.mirroring as mirroring
    from telemirror.directions import DirectionConfig
    from telemirror.messagefilters import EmptyMessageFilter
    from telemirror.mirroring import EventProcessor

    forum = -1002000000009
    db = run(InMemoryDatabase(max_capacity=1000))
    run(db.insert_batch([MirrorMessage(1, BC, 501, forum), MirrorMessage(1, BC, 502, forum)]))

    sent = []

    async def fake_send_message(client, entity, message, **kw):
        sent.append((entity, kw.get("reply_to")))
        return types.Message(id=900 + len(sent), peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    cfgs = [
        DirectionConfig(
            disable_delete=False, disable_edit=False,
            filters=EmptyMessageFilter(), to_topic_id=topic,
        )
        for topic in (10, 20)
    ]
    m, client = _mirroring(db, [_msg(1)])
    m._processor = EventProcessor(
        chat_mapping={BC: {forum: cfgs}},
        database=db,
        client=object(),
        logger=logging.getLogger("test"),
    )
    run(m._sync_broadcast_channel(client))

    assert sent == []


def test_a_post_the_history_walk_skipped_is_not_deleted():
    """An API hiccup can leave a post out of a history page: it's asked again
    by id, and only the really gone one loses its mirrors."""
    db = run(InMemoryDatabase())
    for mid in (1, 2, 3):
        run(db.set_broadcast_sync(BC, {mid: None}))
    m, _ = _mirroring(db, [])
    client = FakeClient([_msg(1)], exists=[_msg(2)])  # 2 skipped by the walk, 3 deleted
    run(m._sync_broadcast_channel(client))
    assert m._processor.calls == [("delete", (3,))]
    assert set(run(db.get_broadcast_sync(BC))) == {1, 2}
