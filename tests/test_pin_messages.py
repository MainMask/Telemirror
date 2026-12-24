"""A pin or an unpin at a source goes to its copies at once (live)."""

import asyncio
import logging
import time

import pytest
from telethon import errors, events, utils
from telethon.tl import types

import telemirror.mirroring as mirroring
from telemirror.directions import DirectionConfig
from telemirror.messagefilters import EmptyMessageFilter
from telemirror.mirroring import EventHandlers, EventProcessor
from telemirror.storage import LEFT_OUT, InMemoryDatabase, MirrorMessage
from tests.conftest import make_message, run

SOURCE = -1001000000000
BROADCAST = -1001000000005
TARGET_A = -1002000000001
TARGET_B = -1002000000002


class _Client:
    def __init__(self, fails_on=None, copies=()):
        self.calls: list[tuple] = []
        self.handlers: list[tuple] = []
        self._fails_on = fails_on
        self._copies = {m.id: m for m in copies}

    def add_event_handler(self, callback, builder):
        self.handlers.append((callback, builder))

    async def pin_message(self, entity, message):
        await self._call("pin", entity, message)

    async def unpin_message(self, entity, message):
        await self._call("unpin", entity, message)

    async def _call(self, what, entity, message):
        if entity == self._fails_on:
            raise errors.FloodWaitError(request=None)
        self.calls.append((what, entity, message))

    async def get_messages(self, entity, ids):
        return [self._copies.get(i) for i in ids]


def _cfg(**kw):
    return DirectionConfig(disable_delete=True, disable_edit=False, filters=EmptyMessageFilter(), **kw)


@pytest.fixture(autouse=True)
def _no_grace(monkeypatch):
    monkeypatch.setattr(mirroring, "_ALBUM_EVENT_GRACE_SEC", 0.05)


def _processor(client, mapping, *rows):
    db = run(InMemoryDatabase())
    if rows:
        run(db.insert_batch(list(rows)))
    return EventProcessor(mapping, db, client, logging.getLogger("test.pins"))


@pytest.mark.parametrize("pinned, what", [(True, "pin"), (False, "unpin")])
def test_every_copy_is_pinned_and_unpinned(pinned, what):
    client = _Client()
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()], TARGET_B: [_cfg()]}},
        MirrorMessage(7, SOURCE, 70, TARGET_A), MirrorMessage(7, SOURCE, 80, TARGET_B),
        MirrorMessage(8, SOURCE, 71, TARGET_A),
    )
    run(proc.pin_messages(SOURCE, [7], pinned))
    assert sorted(client.calls) == [(what, TARGET_B, 80), (what, TARGET_A, 70)]


def test_of_a_post_sent_in_parts_the_first_is_pinned_in_each_topic():
    client = _Client()
    configs = [_cfg(from_topic_id=1, to_topic_id=5), _cfg(from_topic_id=1, to_topic_id=6)]
    proc = _processor(
        client, {SOURCE: {TARGET_A: configs}},
        MirrorMessage(7, SOURCE, 71, TARGET_A, 5, 1), MirrorMessage(7, SOURCE, 70, TARGET_A, 5, 1),
        MirrorMessage(7, SOURCE, 90, TARGET_A, 6, 1),
    )
    run(proc.pin_messages(SOURCE, [7], True))
    assert client.calls == [("pin", TARGET_A, 70), ("pin", TARGET_A, 90)]


def test_a_post_without_a_copy_or_with_another_projects_is_left():
    client = _Client()
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()]}}, MirrorMessage(7, SOURCE, 80, TARGET_B)
    )
    run(proc.pin_messages(SOURCE, [7, 9], True))
    assert client.calls == []


def test_one_channel_failing_doesnt_keep_the_others(caplog):
    client = _Client(fails_on=TARGET_A)
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()], TARGET_B: [_cfg()]}},
        MirrorMessage(7, SOURCE, 70, TARGET_A), MirrorMessage(7, SOURCE, 80, TARGET_B),
    )
    run(proc.pin_messages(SOURCE, [7], True))
    assert client.calls == [("pin", TARGET_B, 80)]
    assert str(TARGET_A) in caplog.text


@pytest.mark.parametrize("error", [errors.ChatNotModifiedError, errors.MessageIdInvalidError])
@pytest.mark.parametrize("pinned, what", [(True, "pin"), (False, "unpin")])
def test_a_copy_already_so_or_gone_doesnt_keep_the_channels_others(error, pinned, what, caplog):
    class Client(_Client):
        async def _call(self, what, entity, message):
            if message == 70:
                raise error(request=None)
            await super()._call(what, entity, message)

    client = Client()
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()]}},
        MirrorMessage(7, SOURCE, 70, TARGET_A), MirrorMessage(8, SOURCE, 71, TARGET_A),
    )
    run(proc.pin_messages(SOURCE, [7, 8], pinned))
    assert client.calls == [(what, TARGET_A, 71)]
    assert "Error" not in caplog.text


@pytest.mark.parametrize("error, done", [
    (ValueError("Request was unsuccessful 6 time(s)"), [10, 30]),
    (errors.FloodWaitError(request=None), [10]),  # the next ones would only meet it too
])
@pytest.mark.parametrize("pinned, what", [(True, "pin"), (False, "unpin")])
def test_one_pin_failing_doesnt_keep_the_channels_others(error, done, pinned, what, caplog):
    class Client(_Client):
        async def _call(self, what, entity, message):
            if message == 20:
                raise error
            await super()._call(what, entity, message)

    client = Client()
    proc = _processor(client, {SOURCE: {TARGET_A: [_cfg()]}}, *ROWS)
    run(proc.pin_messages(SOURCE, [1, 2, 3], pinned))
    assert client.calls == [(what, TARGET_A, i) for i in done]
    assert type(error).__name__ in caplog.text and "sync_pins" in caplog.text


def test_a_pin_waits_for_the_copy_being_sent(monkeypatch):
    client = _Client()
    proc = _processor(client, {SOURCE: {TARGET_A: [_cfg()]}})
    msg = make_message("hello", channel_id=1000)

    async def scenario():
        started, release = asyncio.Event(), asyncio.Event()

        async def fake_send_message(send_client, entity, message, **kw):
            started.set()
            await release.wait()
            return types.Message(id=999, peer_id=types.PeerChannel(1), message="x")

        monkeypatch.setattr(mirroring, "send_message", fake_send_message)
        post = asyncio.ensure_future(proc.new_message(SOURCE, msg, "link"))
        await started.wait()
        pin = asyncio.ensure_future(proc.pin_messages(SOURCE, [msg.id], True))
        await asyncio.sleep(0.1)
        assert client.calls == []
        release.set()
        await asyncio.gather(post, pin)

    run(scenario())
    assert client.calls == [("pin", TARGET_A, 999)]


def test_a_pin_before_the_album_event_waits_for_it():
    client = _Client()
    proc = _processor(client, {SOURCE: {TARGET_A: [_cfg()]}})

    async def scenario():
        pin = asyncio.ensure_future(proc.pin_messages(SOURCE, [7], True))
        await asyncio.sleep(0.01)
        await proc._database.insert_batch([MirrorMessage(7, SOURCE, 70, TARGET_A)])
        await pin

    run(scenario())
    assert client.calls == [("pin", TARGET_A, 70)]


def test_a_pin_during_the_catch_up_waits_for_the_missed_post(monkeypatch):
    monkeypatch.setattr(mirroring, "_CATCH_UP_LOOK_SEC", 0.01)
    client = _Client()
    proc = _processor(client, {SOURCE: {TARGET_A: [_cfg()]}}, MirrorMessage(6, SOURCE, 60, TARGET_A))
    proc.catching_up.add(SOURCE)

    async def scenario():
        pin = asyncio.ensure_future(proc.pin_messages(SOURCE, [6, 7], True))
        await asyncio.sleep(0.2)  # longer than the album's wait
        await proc._database.insert_batch([MirrorMessage(7, SOURCE, 70, TARGET_A)])
        proc.catching_up.discard(SOURCE)
        await pin

    run(scenario())
    assert client.calls == [("pin", TARGET_A, 60), ("pin", TARGET_A, 70)]


def test_a_pin_during_the_catch_up_waits_for_every_channels_copy(monkeypatch):
    """The mirror stopped with the post sent to one of its two channels."""
    monkeypatch.setattr(mirroring, "_CATCH_UP_LOOK_SEC", 0.01)
    client = _Client()
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()], TARGET_B: [_cfg()]}}, MirrorMessage(7, SOURCE, 70, TARGET_A)
    )
    proc.catching_up.add(SOURCE)

    async def scenario():
        pin = asyncio.ensure_future(proc.pin_messages(SOURCE, [7], True))
        await asyncio.sleep(0.05)
        await proc._database.insert_batch([MirrorMessage(7, SOURCE, 80, TARGET_B)])
        proc.catching_up.discard(SOURCE)
        await pin

    run(scenario())
    assert sorted(client.calls) == [("pin", TARGET_B, 80), ("pin", TARGET_A, 70)]


def test_an_unpin_right_after_the_pin_comes_after_it():
    client = _Client()
    proc = _processor(client, {SOURCE: {TARGET_A: [_cfg()]}})

    async def scenario():
        pin = asyncio.ensure_future(proc.pin_messages(SOURCE, [7], True))
        await asyncio.sleep(0.01)
        await proc._database.insert_batch([MirrorMessage(7, SOURCE, 70, TARGET_A)])
        await asyncio.gather(pin, proc.pin_messages(SOURCE, [7], False))

    run(scenario())
    assert client.calls == [("pin", TARGET_A, 70), ("unpin", TARGET_A, 70)]


@pytest.mark.parametrize("unpinned", [1, 2])
@pytest.mark.parametrize("other_pinned", [True, False])
def test_an_album_items_unpin_leaves_the_copy_another_pinned_item_has(unpinned, other_pinned):
    """Item 2 was left out (over the upload limit): its row is on item 1's copy."""
    other = types.Message(id=3 - unpinned, peer_id=utils.get_peer(SOURCE), message="", pinned=other_pinned)
    client = _Client(copies=[other])
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()]}}, MirrorMessage(1, SOURCE, 100, TARGET_A),
        MirrorMessage(2, SOURCE, 100, TARGET_A, source_media_id=LEFT_OUT),
    )
    run(proc.pin_messages(SOURCE, [unpinned], False))
    assert client.calls == ([] if other_pinned else [("unpin", TARGET_A, 100)])


@pytest.mark.parametrize("error", [errors.FloodWaitError(request=None), ConnectionError("lost")])
def test_a_failed_look_at_the_albums_other_item_keeps_that_channel_only(error, caplog):
    class Client(_Client):
        async def get_messages(self, entity, ids):
            raise error

    client = Client()
    proc = _processor(
        client, {SOURCE: {TARGET_A: [_cfg()], TARGET_B: [_cfg()]}},
        MirrorMessage(1, SOURCE, 100, TARGET_A),
        MirrorMessage(2, SOURCE, 100, TARGET_A, source_media_id=LEFT_OUT),
        MirrorMessage(1, SOURCE, 50, TARGET_B),
    )
    run(proc.pin_messages(SOURCE, [1], False))
    assert client.calls == [("unpin", TARGET_B, 50)]
    assert str(TARGET_A) in caplog.text


@pytest.mark.parametrize("pinned, calls", [
    (True, [("pin", -1002000000009, 400)]),
    (False, [("unpin", -1002000000009, 400), ("unpin", -1002000000009, 1030)]),
])
def test_the_channels_posts_in_its_comments_are_telegrams_to_pin_only(pinned, calls):
    group, target_group = -1001000000009, -1002000000009
    root = types.Message(
        id=1030, peer_id=utils.get_peer(target_group), message="post",
        fwd_from=types.MessageFwdHeader(
            date=None, saved_from_peer=utils.get_peer(TARGET_A), saved_from_msg_id=30, channel_post=30),
    )
    comment = types.Message(id=400, peer_id=utils.get_peer(target_group), message="comment")
    client = _Client(copies=[root, comment])
    proc = _processor(
        client,
        {SOURCE: {TARGET_A: [_cfg()]}, group: {target_group: [_cfg(comments_of=SOURCE)]}},
        MirrorMessage(19, group, 1030, target_group), MirrorMessage(40, group, 400, target_group),
    )
    run(proc.pin_messages(group, [19, 40], pinned))
    assert client.calls == calls


@pytest.mark.parametrize("flag, pinned", [(True, True), (None, False)])
def test_the_handler_takes_the_sources_pins_only(flag, pinned):
    seen = []

    class Processor:
        async def pin_messages(self, chat_id, message_ids, pinned):
            seen.append((chat_id, message_ids, pinned))

    client = _Client()
    EventHandlers(client, [SOURCE, BROADCAST], Processor(), broadcast_channel=BROADCAST)
    [(callback, builder)] = [h for h in client.handlers if isinstance(h[1], events.Raw)]

    async def dispatch(channel_id):
        update = types.UpdatePinnedChannelMessages(channel_id, [7], 1, 1, pinned=flag)
        await builder.resolve(client)
        if event := builder.filter(builder.build(update)):
            await callback(event)

    run(dispatch(1000000000))
    run(dispatch(1000000005))  # the broadcast channel
    run(dispatch(1555555555))  # not a source
    assert seen == [(SOURCE, [7], pinned)]


# ── after an outage ──────────────────────────────────────────────────────────

class _Pins(_Client):
    """``pins``: {chat: ids pinned there}; ``fails``: {chat: the errors to raise first}."""

    def __init__(self, pins, fails=None, copies=()):
        super().__init__(copies=copies)
        self.pins, self.fails, self.asked = pins, fails or {}, []

    async def get_messages(self, entity, ids=None, limit=None, filter=None):
        if ids is not None:
            return await super().get_messages(entity, ids)
        self.asked.append(entity if filter is not None else ("posts", entity))
        if filter is None:
            return []  # no posts missed
        if self.fails.get(entity):
            raise self.fails[entity].pop(0)
        return [types.Message(id=i, peer_id=utils.get_peer(entity), message="") for i in self.pins.get(entity, [])]


def _caught_up(client, *rows, down_sec=3600, mapping=None):
    db = run(InMemoryDatabase())
    if rows:
        run(db.insert_batch(list(rows)))
    mirror = mirroring.Mirroring(
        chat_mapping=mapping or {SOURCE: {TARGET_A: [_cfg()]}}, database=db, client=client,
        logger=logging.getLogger("test.pins"),
    )
    mirror._seen_at = {s: time.time() - down_sec for s in mirror._chat_mapping}
    mirror._behind = set(mirror._chat_mapping)
    mirror._processor.catching_up = set(mirror._behind)
    run(asyncio.wait_for(mirror._catch_up(client), 5))
    return mirror


ROWS = [MirrorMessage(i, SOURCE, i * 10, TARGET_A) for i in (1, 2, 3)]


def test_pins_changed_during_an_outage_are_brought_in_line():
    # 1 was unpinned, 2 stayed, 3 was pinned, 9 has no copy; 555: the user's own pin
    client = _Pins({SOURCE: [9, 3, 2], TARGET_A: [555, 20, 10]})
    mirror = _caught_up(client, *ROWS)
    assert client.calls == [("pin", TARGET_A, 30), ("unpin", TARGET_A, 10)]
    assert mirror._behind == set()


def test_the_pins_are_left_after_a_short_restart():
    client = _Pins({SOURCE: [3], TARGET_A: []})
    _caught_up(client, *ROWS, down_sec=60)
    assert client.calls == [] and client.asked == [("posts", SOURCE)]


def test_a_source_without_pins_takes_none_off():
    client = _Pins({SOURCE: [], TARGET_A: [10]})
    _caught_up(client, *ROWS)
    assert client.calls == []


def test_a_post_sent_in_parts_is_in_line_with_its_first_one_pinned():
    client = _Pins({SOURCE: [1], TARGET_A: [10]})
    _caught_up(client, MirrorMessage(1, SOURCE, 10, TARGET_A), MirrorMessage(1, SOURCE, 11, TARGET_A))
    assert client.calls == []


def test_an_album_items_copy_shared_with_a_pinned_one_stays_pinned():
    kept = types.Message(id=1, peer_id=utils.get_peer(SOURCE), message="", pinned=True)
    client = _Pins({SOURCE: [1], TARGET_A: [100]}, copies=[kept])
    _caught_up(client, MirrorMessage(1, SOURCE, 100, TARGET_A),
               MirrorMessage(2, SOURCE, 100, TARGET_A, source_media_id=LEFT_OUT))
    assert client.calls == []


def test_the_comments_groups_pins_are_left():
    client = _Pins({SOURCE: [], -1001000000009: [1], -1002000000009: []})
    _caught_up(client, MirrorMessage(1, -1001000000009, 10, -1002000000009), mapping={
        SOURCE: {TARGET_A: [_cfg()]}, -1001000000009: {-1002000000009: [_cfg(comments_of=SOURCE)]}})
    assert client.calls == [] and -1001000000009 not in client.asked


def test_one_target_unread_doesnt_keep_the_others_nor_the_source_behind(caplog):
    client = _Pins({SOURCE: [1], TARGET_B: []}, fails={TARGET_A: [ValueError("no access")]})
    mirror = _caught_up(
        client, MirrorMessage(1, SOURCE, 10, TARGET_A), MirrorMessage(1, SOURCE, 80, TARGET_B),
        mapping={SOURCE: {TARGET_A: [_cfg()], TARGET_B: [_cfg()]}})
    assert ("pin", TARGET_B, 80) in client.calls
    assert mirror._behind == set() and "no access" in caplog.text and "sync_pins" in caplog.text


def test_a_source_whose_pins_arent_read_is_told_with_what_to_do(caplog):
    client = _Pins({TARGET_A: []}, fails={SOURCE: [ConnectionError("lost")]})
    mirror = _caught_up(client, *ROWS)
    assert client.calls == [] and mirror._behind == set()
    assert "lost" in caplog.text and "sync_pins" in caplog.text


def test_a_flood_on_the_pins_is_waited_out_and_keeps_no_posts():
    """Every source's posts first; the pins again after the wait, not the posts."""
    flood = errors.FloodWaitError(request=None, capture=0)
    other = SOURCE - 1
    client = _Pins({SOURCE: [1], TARGET_A: []}, fails={SOURCE: [flood]})
    mirror = _caught_up(client, *ROWS, mapping={SOURCE: {TARGET_A: [_cfg()]}, other: {TARGET_B: [_cfg()]}})
    assert client.calls == [("pin", TARGET_A, 10)]
    assert client.asked == [("posts", SOURCE), ("posts", other), SOURCE, SOURCE, TARGET_A, other]
    assert mirror._behind == set()


def test_a_source_whose_posts_failed_isnt_synced_and_stays_behind():
    class Client(_Pins):
        async def get_messages(self, entity, ids=None, limit=None, filter=None):
            if filter is None:
                raise ValueError("gone")
            return await super().get_messages(entity, ids, limit, filter)

    client = Client({SOURCE: [1], TARGET_A: []})
    mirror = _caught_up(client, *ROWS)
    assert client.asked == [] and mirror._behind == {SOURCE}
