"""new_message must persist each fan-out mapping as soon as it's sent — before
any per-target send_delay sleep — so a kill during that sleep can't leave an
already-delivered message untracked (pass 13). Before pass 13, all fan-out
mappings were batched into a single insert_batch call after the whole
fan-out loop returned, which this file's history called out explicitly; that
batching is what created the crash-duplication window."""

import asyncio
import logging

import pytest
from telethon import errors
from telethon.tl import types

import telemirror.mirroring as mirroring
from telemirror.directions import DirectionConfig
from telemirror.messagefilters import EmptyMessageFilter, MediaDownloadError
from telemirror.mirroring import EventProcessor
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import make_message, run

SOURCE = -1001000000000
TARGETS = [-1002000000001, -1002000000002, -1002000000003]


def _cfg():
    return DirectionConfig(
        disable_delete=False, disable_edit=False, filters=EmptyMessageFilter()
    )


def test_insert_batch_per_successful_target(monkeypatch):
    """Each successful send is flushed on its own (one insert_batch call per
    target, immediately after that target's send) rather than accumulated
    into one call at the end of the fan-out."""
    db = run(InMemoryDatabase())

    batches = []
    real_insert_batch = db.insert_batch

    async def spy_batch(entities):
        batches.append(list(entities))
        await real_insert_batch(entities)

    monkeypatch.setattr(db, "insert_batch", spy_batch)

    async def fake_send_message(client, entity, message, **kw):
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    proc = EventProcessor(
        chat_mapping={SOURCE: {t: [_cfg()] for t in TARGETS}},
        database=db,
        client=object(),
        logger=logging.getLogger("test"),
    )

    msg = make_message("hello", channel_id=1000)
    run(proc.new_message(SOURCE, msg, "https://t.me/c/1000/1"))

    assert len(batches) == 3
    assert all(len(b) == 1 for b in batches)
    assert {b[0].mirror_channel for b in batches} == set(TARGETS)
    assert len(run(db.get_messages(msg.id, SOURCE))) == 3


def test_db_write_happens_before_send_delay_sleep(monkeypatch):
    """A kill during the send_delay sleep must not lose an already-sent
    target's tracking row: the DB write has to happen first."""
    db = run(InMemoryDatabase())

    events = []
    real_insert_batch = db.insert_batch

    async def spy_batch(entities):
        events.append("insert_batch")
        await real_insert_batch(entities)

    monkeypatch.setattr(db, "insert_batch", spy_batch)

    async def fake_send_message(client, entity, message, **kw):
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    real_sleep = asyncio.sleep

    async def spy_sleep(delay, *a, **kw):
        events.append("sleep")
        await real_sleep(0)  # don't actually wait in the test

    monkeypatch.setattr(mirroring.asyncio, "sleep", spy_sleep)

    cfg = DirectionConfig(
        disable_delete=False, disable_edit=False, filters=EmptyMessageFilter(),
        send_delay=0.5,
    )
    proc = EventProcessor(
        chat_mapping={SOURCE: {t: [cfg] for t in TARGETS}},
        database=db,
        client=object(),
        logger=logging.getLogger("test"),
    )

    msg = make_message("hello", channel_id=1000)
    run(proc.new_message(SOURCE, msg, "https://t.me/c/1000/1"))

    assert events == ["insert_batch", "sleep"] * len(TARGETS)


def test_insert_batch_failure_is_logged_not_raised(monkeypatch, caplog):
    db = run(InMemoryDatabase())

    async def boom(entities):
        raise RuntimeError("db down")

    monkeypatch.setattr(db, "insert_batch", boom)

    async def fake_send_message(client, entity, message, **kw):
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    logger = logging.getLogger("test.insert_batch")
    proc = EventProcessor(
        chat_mapping={SOURCE: {TARGETS[0]: [_cfg()]}},
        database=db,
        client=object(),
        logger=logger,
    )

    with caplog.at_level(logging.ERROR, logger="test.insert_batch"):
        run(proc.new_message(SOURCE, make_message("hi", channel_id=1000), "link"))

    assert any("sent but NOT tracked" in r.message for r in caplog.records)


@pytest.mark.parametrize(
    "exc", [errors.FloodWaitError, errors.FloodPremiumWaitError]
)
def test_flood_wait_propagates_out_of_handle_exceptions(monkeypatch, exc):
    """The __handle_exceptions decorator swallows everything except a >threshold
    FloodWait, which must reach past_mode's retry wrapper."""
    db = run(InMemoryDatabase())

    async def flooding_send(client, entity, message, **kw):
        raise exc(request=None)

    monkeypatch.setattr(mirroring, "send_message", flooding_send)

    proc = EventProcessor(
        chat_mapping={SOURCE: {TARGETS[0]: [_cfg()]}},
        database=db,
        client=object(),
        logger=logging.getLogger("test.flood"),
    )

    with pytest.raises(exc):
        run(proc.new_message(SOURCE, make_message("hi", channel_id=1000), "link"))


class _MDEFilter:
    restricted_content_allowed = False

    async def process(self, message, event_type):
        raise MediaDownloadError("t.me/c/1/2: exhausted")


def test_new_message_sets_strict_media_mode_from_flag():
    """The per-message contextvar the media filters read mirrors the processor's
    strict_media_errors flag."""
    from telemirror.messagefilters import strict_media_mode

    seen = []

    class _Spy:
        restricted_content_allowed = False

        async def process(self, message, event_type):
            seen.append(strict_media_mode.get())
            raise MediaDownloadError("stop here")

    cfg = DirectionConfig(disable_delete=False, disable_edit=False, filters=_Spy())
    for flag in (True, False):
        proc = EventProcessor(
            chat_mapping={SOURCE: {TARGETS[0]: [cfg]}},
            database=run(InMemoryDatabase()),
            client=object(),
            logger=logging.getLogger("test.ctx"),
            strict_media_errors=flag,
        )
        try:
            run(proc.new_message(SOURCE, make_message("hi", channel_id=1000), "link"))
        except MediaDownloadError:
            pass
    assert seen == [True, False]


def test_media_download_error_propagates_out_of_handle_exceptions():
    """A filter that re-raises MediaDownloadError (strict_media_mode / past_mode)
    reaches past_mode's retry wrapper — __handle_exceptions does not swallow it,
    same as a >threshold FloodWait."""
    cfg = DirectionConfig(
        disable_delete=False, disable_edit=False, filters=_MDEFilter()
    )
    proc = EventProcessor(
        chat_mapping={SOURCE: {TARGETS[0]: [cfg]}},
        database=run(InMemoryDatabase()),
        client=object(),
        logger=logging.getLogger("test.mde"),
        strict_media_errors=True,
    )
    with pytest.raises(MediaDownloadError):
        run(proc.new_message(SOURCE, make_message("hi", channel_id=1000), "link"))


def test_already_mirrored_target_is_not_resent(monkeypatch):
    """Idempotency guard: a target that already holds a mirror of this source
    message is skipped, so a past_mode retry can't create a duplicate."""
    db = run(InMemoryDatabase())
    msg = make_message("hi", channel_id=1000)
    run(db.insert_batch([MirrorMessage(msg.id, SOURCE, 999, TARGETS[0])]))

    sent_to = []

    async def spy_send(client, entity, message, **kw):
        sent_to.append(entity)
        return types.Message(id=1, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", spy_send)

    proc = EventProcessor(
        chat_mapping={SOURCE: {TARGETS[0]: [_cfg()], TARGETS[1]: [_cfg()]}},
        database=db,
        client=object(),
        logger=logging.getLogger("test.idem"),
    )
    run(proc.new_message(SOURCE, msg, "link"))

    assert sent_to == [TARGETS[1]]  # TARGETS[0] skipped — already mirrored


def test_media_download_error_mid_fanout_persists_already_sent_targets(monkeypatch):
    """A filter raising MediaDownloadError on a later target must still flush the
    rows for targets already delivered (same contract as a mid-fan-out flood)."""
    db = run(InMemoryDatabase())

    async def fake_send_message(client, entity, message, **kw):
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    proc = EventProcessor(
        chat_mapping={
            SOURCE: {
                TARGETS[0]: [_cfg()],                       # EmptyMessageFilter — sends
                TARGETS[1]: [DirectionConfig(               # raises before sending
                    disable_delete=False, disable_edit=False, filters=_MDEFilter()
                )],
            }
        },
        database=db,
        client=object(),
        logger=logging.getLogger("test.mde"),
        strict_media_errors=True,
    )

    msg = make_message("hi", channel_id=1000)
    with pytest.raises(MediaDownloadError):
        run(proc.new_message(SOURCE, msg, "link"))

    tracked = run(db.get_messages(msg.id, SOURCE))
    assert {m.mirror_channel for m in tracked} == {TARGETS[0]}


@pytest.mark.parametrize(
    "exc", [errors.FloodWaitError, errors.FloodPremiumWaitError]
)
def test_flood_mid_fanout_persists_already_sent_targets(monkeypatch, exc):
    """A flood on a later fan-out target must still flush the rows for targets
    that were already delivered before the exception unwinds."""
    db = run(InMemoryDatabase())

    async def fake_send_message(client, entity, message, **kw):
        if entity == TARGETS[1]:
            raise exc(request=None)
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)

    proc = EventProcessor(
        chat_mapping={SOURCE: {t: [_cfg()] for t in TARGETS}},
        database=db,
        client=object(),
        logger=logging.getLogger("test.flood"),
    )

    msg = make_message("hi", channel_id=1000)
    with pytest.raises(exc):
        run(proc.new_message(SOURCE, msg, "link"))

    tracked = run(db.get_messages(msg.id, SOURCE))
    assert {m.mirror_channel for m in tracked} == {TARGETS[0]}


def test_before_send_is_asked_only_by_a_post_about_to_go_and_can_put_it_off(monkeypatch):
    """A drip's turn on the account (``telemirror.past``): asked past the skips
    and filters only — a post filtered out or copied already isn't held up —
    and its ``SendLater`` ends the fan-out, nothing sent, out to the drip (not
    taken for a failure and swallowed: the drip would go on past the post)."""
    from telemirror.messagefilters.base import FilterAction, FilterResult

    class Discard:
        restricted_content_allowed = False

        async def process(self, entity, event_type):
            return FilterResult(FilterAction.DISCARD, entity)

    db = run(InMemoryDatabase())
    asked, sent = [], []

    async def before_send():
        asked.append(True)
        raise mirroring.SendLater

    async def fake_send_message(client, entity, message, **kw):
        sent.append(entity)
        return types.Message(id=555, peer_id=types.PeerChannel(1), message="x")

    monkeypatch.setattr(mirroring, "send_message", fake_send_message)
    filtered = DirectionConfig(disable_delete=False, disable_edit=False, filters=Discard())
    proc = EventProcessor(chat_mapping={SOURCE: {TARGETS[0]: [filtered], TARGETS[1]: [_cfg()]}},
                          database=db, client=object(), logger=logging.getLogger("test"),
                          before_send=before_send)
    run(db.insert_batch([MirrorMessage(1, SOURCE, 900, TARGETS[1])]))  # copied there already
    run(proc.new_message(SOURCE, make_message("hello", channel_id=1000), "https://t.me/c/1000/1"))
    assert asked == [] and sent == []

    second = make_message("hello", channel_id=1000)
    second.id = 2
    with pytest.raises(mirroring.SendLater):
        run(proc.new_message(SOURCE, second, "https://t.me/c/1000/2"))
    assert asked == [True] and sent == []
