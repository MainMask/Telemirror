"""``comments_of``: a channel's discussion group copied into the group of the
channel's copy — comments go under the copies of their posts, links lead to
our messages; and links between our chats, topics and long captions."""

import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from telethon import errors, utils
from telethon.tl import types

import telemirror.mirroring as mirroring
import telemirror.past as past
from telemirror.directions import DirectionConfig, PastModeConfig
from telemirror.messagefilters import EmptyMessageFilter, MediaDownloadError
from telemirror.mirroring import EventProcessor
from telemirror.storage import InMemoryDatabase, MirrorMessage
from tests.conftest import import_config, make_message, run


def _id(raw):
    return utils.get_peer_id(types.PeerChannel(raw))


SRC, GROUP, TGT, TGT_GROUP, OTHER, OTHER_TGT = (_id(2000000000 + n) for n in range(1, 7))
FALLBACK = "https://t.me/ours"
_LOG = logging.getLogger("test.comments")


def _cfg(**kw):
    return DirectionConfig(disable_delete=False, disable_edit=False, filters=EmptyMessageFilter(),
                           fallback_link_url=FALLBACK, **kw)


MAPPING = {
    SRC: {TGT: [_cfg()]},
    GROUP: {TGT_GROUP: [_cfg(comments_of=SRC)]},
    OTHER: {OTHER_TGT: [_cfg(from_topic_id=7, to_topic_id=70), _cfg(from_topic_id=8, to_topic_id=80)]},
}


def _link(chat, msg, tail=""):
    return f"https://t.me/c/{utils.resolve_id(chat)[0]}/{msg}{tail}"


def _message(id, text="x", reply_to=None, top=None, post=None, url=None):
    m = make_message(text, channel_id=utils.resolve_id(GROUP)[0])
    m.id = id
    m._chat = SimpleNamespace(noforwards=False)
    if reply_to:
        m.reply_to = types.MessageReplyHeader(reply_to_msg_id=reply_to, reply_to_top_id=top)
    if post:
        m.fwd_from = types.MessageFwdHeader(
            date=None, saved_from_peer=utils.get_peer(SRC), saved_from_msg_id=post, channel_post=post,
        )
    if url:
        m.entities = [types.MessageEntityTextUrl(0, len(text), url)]
    return m


class _Client:
    """GROUP's messages; the posts of TGT stand in TGT_GROUP as id + 1000."""

    def __init__(self, *messages):
        self.messages = {m.id: m for m in messages}
        self.asked = 0

    async def get_messages(self, entity, ids):
        assert entity == GROUP
        return self.messages.get(ids)

    async def __call__(self, request):
        self.asked += 1
        assert request.peer == TGT
        if request.msg_id == 666:
            raise errors.MsgIdInvalidError(None)
        return SimpleNamespace(messages=[
            types.Message(id=request.msg_id + 1000 + n, peer_id=utils.get_peer(TGT_GROUP), message="") for n in (1, 0)
        ])


def _processor(client, *rows):
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(*r) for r in rows]))
    return EventProcessor(chat_mapping=MAPPING, database=db, client=client, logger=_LOG), db


@pytest.fixture(autouse=True)
def no_waits(monkeypatch):
    monkeypatch.setattr(mirroring, "_COMMENT_ROOT_WAITS", (0, 0, 0))


@pytest.fixture
def sent(monkeypatch):
    out = []

    async def send_message(client, entity, message, reply_to=None, **kw):
        out.append((entity, message.id, reply_to))
        return types.Message(id=5000 + message.id, peer_id=utils.get_peer(entity), message="")

    monkeypatch.setattr(mirroring, "send_message", send_message)
    return out


def test_the_channels_post_in_its_group_is_not_copied(sent):
    post = _message(19, post=3)
    proc, _ = _processor(_Client(post), (3, SRC, 30, TGT))
    run(proc.new_message(GROUP, post, "l"))
    assert sent == []


def test_a_comment_goes_under_our_copy_of_the_post(sent):
    client = _Client(_message(19, post=3))
    proc, _ = _processor(client, (3, SRC, 30, TGT))
    run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
    run(proc.new_message(GROUP, _message(21, reply_to=20, top=19), "l"))  # an answer to a comment
    run(proc.new_message(GROUP, _message(22, reply_to=404, top=19), "l"))  # to one not copied
    run(proc.new_message(GROUP, _message(23), "l"))  # not a comment
    assert sent == [(TGT_GROUP, 20, 1030), (TGT_GROUP, 21, 5020), (TGT_GROUP, 22, 1030), (TGT_GROUP, 23, None)]
    assert client.asked == 1  # the root is found once


@pytest.mark.parametrize("rows", [(), ((3, SRC, 666, TGT),)])
def test_a_comment_of_a_post_with_no_copy_is_skipped(sent, rows):
    proc, _ = _processor(_Client(_message(19, post=3)), *rows)
    run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
    assert sent == []


def test_an_answer_to_a_lost_message_outside_the_threads_is_sent(sent):
    proc, _ = _processor(_Client())
    run(proc.new_message(GROUP, _message(20, reply_to=18), "l"))
    assert sent == [(TGT_GROUP, 20, None)]


def test_an_edit_of_the_channels_post_in_its_group_is_telegrams():
    post = _message(19, post=3)
    proc, _ = _processor(_Client(post), (19, GROUP, 1030, TGT_GROUP))
    run(proc.edit_message(GROUP, post, "l"))  # the client has no edit_message: would fail


def _rewritten(proc, url, chat=TGT, topic=None):
    m = _message(1, "link", url=url)
    run(proc._rewrite_links(m, SRC, chat, FALLBACK, {}, topic))
    return m.entities[0].url


@pytest.mark.parametrize("url, to", [
    (_link(GROUP, 40, "?thread=19"), _link(TGT_GROUP, 400, "?thread=1030")),
    (_link(GROUP, 40), _link(TGT_GROUP, 400)),
    (_link(GROUP, 19), _link(TGT_GROUP, 1030)),  # the post in the group
    (_link(GROUP, 41, "?thread=19"), FALLBACK),  # a comment not copied
    (_link(OTHER, 5), _link(OTHER_TGT, 50)),  # another source's post
    (_link(OTHER, 7), _link(OTHER_TGT, 70)),  # a topic
    (_link(_id(2999999999), 5), FALLBACK),  # a private chat not ours
    (_link(TGT, 5), _link(TGT, 5)),  # our own
])
def test_links_lead_to_our_chats(url, to):
    proc, _ = _processor(
        _Client(_message(19, post=3)),
        (3, SRC, 30, TGT), (40, GROUP, 400, TGT_GROUP), (5, OTHER, 50, OTHER_TGT, 70, 7),
    )
    assert _rewritten(proc, url) == to


def test_a_link_to_another_topic_of_the_same_forum():
    proc, _ = _processor(_Client(), (5, OTHER, 50, OTHER_TGT, 70, 7))
    assert _rewritten(proc, _link(OTHER, 7, "/5"), OTHER_TGT, 80) == _link(OTHER_TGT, 50)


def test_the_link_pass_fixes_the_text_of_a_long_caption():
    text = "see " + "x" * 1100
    source = make_message(text, media=types.MessageMediaPhoto(photo=types.PhotoEmpty(id=1)))
    source.id = 10
    source.entities = [types.MessageEntityTextUrl(0, 3, _link(SRC, 77))]

    def copy(id, message="", reply_to=None, media=None):
        return types.Message(
            id=id, peer_id=utils.get_peer(TGT), message=message, media=media,
            reply_to=types.MessageReplyHeader(reply_to_msg_id=reply_to) if reply_to else None,
        )

    mirrors = {
        30: copy(30, media=types.MessageMediaPhoto(photo=types.PhotoEmpty(id=2))),
        31: copy(31, "a copied answer", reply_to=30),
        32: copy(32, text, reply_to=30),
    }
    edits = []

    class Client:
        async def get_messages(self, entity, ids):
            return [source] if entity == SRC else [mirrors.get(i) for i in ids]

        async def edit_message(self, entity, message, text, formatting_entities, link_preview):
            edits.append((message, formatting_entities[0].url))

    db = run(InMemoryDatabase())
    run(db.insert_batch([
        MirrorMessage(10, SRC, 30, TGT), MirrorMessage(11, SRC, 31, TGT), MirrorMessage(77, SRC, 90, TGT),
    ]))
    cfg = _cfg(past_mode=PastModeConfig(full_history=True, send_delay=0))
    assert run(past._edit_links_pass(Client(), db, {(SRC, TGT): [cfg]}, _LOG, chat_mapping=MAPPING))
    assert edits == [(32, _link(TGT, 90))]


@pytest.mark.parametrize("groups, error", [
    ({SRC: GROUP, TGT: TGT_GROUP}, None),
    ({SRC: OTHER, TGT: TGT_GROUP}, "isn't the discussion group of"),
    ({SRC: GROUP, TGT: None}, "isn't the discussion group of"),
])
def test_a_replay_checks_the_groups_first(groups, error):
    class Client:
        async def __call__(self, request):
            group = groups[request.channel]
            return SimpleNamespace(full_chat=SimpleNamespace(
                linked_chat_id=group and utils.resolve_id(group)[0]))

    pairs = {(GROUP, TGT_GROUP): MAPPING[GROUP][TGT_GROUP]}
    if error is None:
        run(past._open_discussions(Client(), pairs, MAPPING))
    else:
        with pytest.raises(ValueError, match=error):
            run(past._open_discussions(Client(), pairs, MAPPING))


def test_config(tmp_path):
    code = "from telemirror.config import CHAT_MAPPING as m; print(m[-1003][-1004][0].comments_of)"
    comments = "  - from: [-1003]\n    to: [-1004]\n    comments_of: -1001\n"
    channel = "  - from: [-1001]\n    to: [-1002]\n"
    assert import_config(tmp_path, code, "directions:\n" + channel + comments).stdout.strip() == "-1001"
    out = import_config(tmp_path / "b", code, "directions:\n" + comments + channel)
    assert "comments_of -1001 must be the source of a direction above this one" in out.stderr


def test_links_are_fixed_as_soon_as_a_channel_is_copied(monkeypatch):
    log = []

    async def replay(client, database, source, target, cfgs, logger, total):
        log.append(("copied", source))
        return 1

    async def links(client, database, pairs, logger):
        log.append(("links", [source for source, _ in pairs]))
        return True

    async def nothing(*a):
        pass

    class Client:
        async def get_messages(self, entity, limit):
            return SimpleNamespace(total=1)

    monkeypatch.setattr(past, "_replay_with_retry", replay)
    monkeypatch.setattr(past, "_edit_links_pass", links)
    monkeypatch.setattr(past, "_open_discussions", nothing)
    monkeypatch.setattr(past, "cancel_on_sigterm", lambda: None)
    pairs = {(source, target): cfgs for source, targets in MAPPING.items() for target, cfgs in targets.items()}
    run(past._replay_all(Client(), None, pairs, _LOG))
    assert log == [
        ("copied", SRC), ("links", [SRC]),
        ("copied", GROUP), ("links", [SRC, GROUP]),
        ("copied", OTHER), ("links", [OTHER]),
        ("links", [SRC, GROUP, OTHER]),
    ]


# --- the code review's findings ------------------------------------------

def test_a_comment_waits_for_its_post_on_its_way(sent):
    """Live: the post's copy is still being sent when the comment comes."""
    proc, db = _processor(_Client(_message(19, post=3)))

    async def both():
        async def post():
            async with proc._track_fanout([(SRC, 3)]):
                await asyncio.sleep(0.05)
                await db.insert_batch([MirrorMessage(3, SRC, 30, TGT)])

        copying = asyncio.create_task(post())
        await asyncio.sleep(0)
        await proc.new_message(GROUP, _message(20, reply_to=19), "l")
        await copying

    run(both())
    assert sent == [(TGT_GROUP, 20, 1030)]


def test_a_comment_waits_for_telegram_to_put_the_post_into_our_group(sent):
    class Late(_Client):
        async def __call__(self, request):
            if self.asked < 2:
                self.asked += 1
                raise errors.MsgIdInvalidError(None)
            return await super().__call__(request)

    proc, _ = _processor(Late(_message(19, post=3)), (3, SRC, 30, TGT))
    run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
    assert sent == [(TGT_GROUP, 20, 1030)]


def _replaying(client, *rows, checkpoint=None, last_n=None, since_date=None):
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(*r) for r in rows]))
    if checkpoint is not None:
        run(db.set_past_mode_checkpoint(SRC, TGT, checkpoint))
    past_mode = PastModeConfig(full_history=not (last_n or since_date), last_n=last_n, since_date=since_date)
    return EventProcessor(chat_mapping={**MAPPING, SRC: {TGT: [_cfg(past_mode=past_mode)]}}, database=db,
                          client=client, logger=_LOG, strict_media_errors=True)


class _WithPosts(_Client):
    """The channel's posts are still there but for those of `gone`."""

    def __init__(self, *messages, gone=(), copied_at=datetime(2026, 1, 1, tzinfo=timezone.utc)):
        super().__init__(*messages)
        self.gone, self.copied_at = gone, copied_at

    async def get_messages(self, entity, ids):
        if entity == SRC:
            return None if ids in self.gone else SimpleNamespace(date=datetime(2026, 1, 1, tzinfo=timezone.utc))
        if entity == TGT:
            return SimpleNamespace(date=self.copied_at)
        return await super().get_messages(entity, ids)


def test_a_replays_comment_of_a_post_not_copied_yet_is_not_skipped(sent):
    with pytest.raises(mirroring.PostNotCopiedYet):
        run(_replaying(_WithPosts(_message(19, post=3)), checkpoint=2).new_message(
            GROUP, _message(20, reply_to=19), "l"))


@pytest.mark.parametrize("kw, gone", [
    ({"checkpoint": 3}, ()),  # gone through: filtered out
    ({"checkpoint": 2}, (3,)),  # deleted
    ({"checkpoint": 2, "last_n": 5}, ()),  # the channel's pass won't come to it
    ({"since_date": "2026-02-01"}, ()),
])
def test_a_replays_comment_of_a_post_that_wont_be_copied_is_skipped(sent, monkeypatch, kw, gone):
    monkeypatch.setattr(mirroring, "_COMMENT_ROOT_WAITS", (60, 60))  # and at once
    run(_replaying(_WithPosts(_message(19, post=3), gone=gone), **kw).new_message(
        GROUP, _message(20, reply_to=19), "l"))
    assert sent == []


def test_a_replay_copies_the_channels_new_posts_before_their_comments(monkeypatch):
    log = []

    async def replay(client, database, source, target, cfgs, logger, total=None):
        log.append(source)
        if source == GROUP and log.count(GROUP) == 1:
            raise mirroring.PostNotCopiedYet("post")
        return 1

    async def links(*a):
        return True

    class Client:
        async def get_messages(self, entity, limit):
            return SimpleNamespace(total=1)

    monkeypatch.setattr(past, "_replay_with_retry", replay)
    monkeypatch.setattr(past, "_edit_links_pass", links)
    monkeypatch.setattr(past, "_open_discussions", links)
    monkeypatch.setattr(past, "cancel_on_sigterm", lambda: None)
    run(past._replay_all(Client(), None, {(s, t): c for s, ts in MAPPING.items() for t, c in ts.items()}, _LOG))
    assert log == [SRC, GROUP, SRC, GROUP, OTHER]


class _Down(_Client):
    async def __call__(self, request):
        raise ConnectionError("down")


def test_a_replay_tries_a_comment_again_when_telegram_doesnt_answer(sent):
    with pytest.raises(MediaDownloadError) as e:
        run(_replaying(_Down(_message(19, post=3)), (3, SRC, 30, TGT)).new_message(
            GROUP, _message(20, reply_to=19), "l"))
    assert e.value.message_id == 20


def test_a_live_comments_failed_lookup_fails_only_that_target(sent):
    proc, _ = _processor(_Down(_message(19, post=3)), (3, SRC, 30, TGT))
    proc._chat_mapping = {**MAPPING, GROUP: {**MAPPING[GROUP], OTHER_TGT: [_cfg()]}}
    run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
    assert sent == [(OTHER_TGT, 20, None)]


@pytest.mark.parametrize("url", [_link(GROUP, 19), _link(GROUP, 40, "?thread=19")])
def test_the_link_pass_leaves_a_link_telegram_didnt_answer_about(url):
    source = make_message("link")
    source.id, source.entities = 10, [types.MessageEntityTextUrl(0, 4, url)]

    class Client(_Down):
        async def get_messages(self, entity, ids):
            return [source] if entity == SRC else await super().get_messages(entity, ids)

    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(10, SRC, 31, TGT), MirrorMessage(3, SRC, 30, TGT),
                         MirrorMessage(40, GROUP, 400, TGT_GROUP)]))
    cfg = _cfg(past_mode=PastModeConfig(full_history=True, send_delay=0))
    # no edit (the client has no edit_message), and worth another pass
    assert run(past._edit_links_pass(
        Client(_message(19, post=3)), db, {(SRC, TGT): [cfg]}, _LOG, chat_mapping=MAPPING)) is False


def test_an_edit_still_reaches_a_plain_copy_of_the_channels_post():
    edits = []

    class Client:
        async def edit_message(self, entity, *a, **kw):
            edits.append(entity)

    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(19, GROUP, 1030, TGT_GROUP), MirrorMessage(19, GROUP, 77, OTHER_TGT)]))
    mapping = {SRC: MAPPING[SRC], GROUP: {**MAPPING[GROUP], OTHER_TGT: [_cfg()]}}
    proc = EventProcessor(chat_mapping=mapping, database=db, client=Client(), logger=_LOG)
    run(proc.edit_message(GROUP, _message(19, post=3), "l"))
    assert edits == [OTHER_TGT]


def test_several_copies_here_are_not_replaced_by_the_one_elsewhere():
    db = run(InMemoryDatabase())
    run(db.insert_batch([
        MirrorMessage(5, OTHER, 50, OTHER_TGT, None, 7), MirrorMessage(5, OTHER, 51, OTHER_TGT, None, 8),
        MirrorMessage(5, OTHER, 60, TGT),
    ]))
    mapping = {OTHER: {OTHER_TGT: [_cfg(from_topic_id=7), _cfg(from_topic_id=8)], TGT: [_cfg()]}}
    proc = EventProcessor(chat_mapping=mapping, database=db, client=_Client(), logger=_LOG)
    assert _rewritten(proc, _link(OTHER, 5), OTHER_TGT) == FALLBACK


def test_all_parts_of_a_long_comment_go_under_the_post(monkeypatch):
    replies = []

    async def send_message(client, entity, message, reply_to=None, **kw):
        replies.append(reply_to)
        return types.Message(id=5000, peer_id=utils.get_peer(entity), message="")

    monkeypatch.setattr(mirroring, "send_message", send_message)
    proc, _ = _processor(_Client(_message(19, post=3)), (3, SRC, 30, TGT))
    run(proc.new_message(GROUP, _message(20, "x" * 4090 + " " + "y" * 300, reply_to=19), "l"))
    assert replies == [1030, 1030]


_CHANNEL = "directions:\n  - from: [-1001]\n    to: [-1002]\n"


@pytest.mark.parametrize("head, direction", [
    ("mode: forward\n", "    to: [-1004]\n"),
    ("", '    to: ["-1004#5"]\n'),
    ("", "    to: [-1004]\n    past_mode: {full_history: true, drip: {seconds: 30}}\n"),
])
def test_config_refuses_what_comments_cant_go_with(tmp_path, head, direction):
    out = import_config(tmp_path, "import telemirror.config",
                        head + _CHANNEL + "  - from: [-1003]\n" + direction + "    comments_of: -1001\n")
    assert "comments_of doesn't go with mode: forward, past_mode: drip or topics" in out.stderr


def test_a_broadcast_doesnt_go_to_the_comments_group(tmp_path):
    out = import_config(
        tmp_path, "from telemirror.config import CHAT_MAPPING as m; print(list(m[-1009]))",
        "broadcast_channel: -1009\n" + _CHANNEL + "  - from: [-1003]\n    to: [-1004]\n    comments_of: -1001\n")
    assert out.stdout.strip() == "[-1002]"


@pytest.mark.parametrize("above", [True, False])
def test_config_refuses_comments_of_a_channel_with_a_drip(tmp_path, above):
    """Wherever the channel's paced direction stands."""
    comments = "  - from: [-1003]\n    to: [-1004]\n    comments_of: -1001\n    past_mode: {full_history: true}\n"
    paced = "  - from: [-1001]\n    to: [-1007]\n    past_mode: {full_history: true, drip: {seconds: 30}}\n"
    out = import_config(tmp_path, "import telemirror.config",
                        _CHANNEL + (paced + comments if above else comments + paced))
    assert "drip doesn't go with another direction's comments_of: -1001" in out.stderr


def _stub_replay(monkeypatch, replay):
    log = []

    async def links(client, database, pairs, logger):
        log.append([source for source, _ in pairs])
        return True

    async def nothing(*a):
        pass

    monkeypatch.setattr(past, "_replay_with_retry", replay)
    monkeypatch.setattr(past, "_edit_links_pass", links)
    monkeypatch.setattr(past, "_open_discussions", nothing)
    monkeypatch.setattr(past, "cancel_on_sigterm", lambda: None)

    class Client:
        async def get_messages(self, entity, limit):
            return SimpleNamespace(total=1)

    pairs = {(s, t): c for s, ts in MAPPING.items() for t, c in ts.items()}
    return log, lambda: run(past._replay_all(Client(), None, pairs, _LOG))


def test_a_replay_doesnt_go_round_one_comment_forever(monkeypatch):
    async def replay(client, database, source, target, cfgs, logger, total=None):
        if source == GROUP:
            raise mirroring.PostNotCopiedYet("the same post")
        return 1

    _, go = _stub_replay(monkeypatch, replay)
    with pytest.raises(mirroring.PostNotCopiedYet):
        go()


def test_a_restarted_replay_doesnt_look_through_the_links_of_done_channels(monkeypatch):
    async def replay(client, database, source, target, cfgs, logger, total=None):
        return 1 if source == OTHER else 0

    log, go = _stub_replay(monkeypatch, replay)
    go()
    assert log == [[OTHER], [SRC, GROUP, OTHER]]


def test_a_comments_pass_that_waited_for_a_post_has_its_links_fixed(monkeypatch):
    """What it copied before the wait isn't in the last run's count."""
    runs = []

    async def replay(client, database, source, target, cfgs, logger, total=None):
        runs.append(source)
        if source == GROUP and runs.count(GROUP) == 1:
            raise mirroring.PostNotCopiedYet("a new post")
        return 0

    log, go = _stub_replay(monkeypatch, replay)
    go()
    assert log == [[SRC, GROUP], [SRC, GROUP, OTHER]]


def test_a_live_comment_waits_for_the_posts_missed_while_the_mirror_was_down(sent, monkeypatch):
    monkeypatch.setattr(mirroring, "_CATCH_UP_LOOK_SEC", 0.01)
    proc, db = _processor(_Client(_message(19, post=3)))
    proc.catching_up = {SRC}

    async def both():
        comment = asyncio.create_task(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
        await asyncio.sleep(0.05)
        assert sent == []
        await db.insert_batch([MirrorMessage(3, SRC, 30, TGT)])
        proc.catching_up.discard(SRC)
        await comment

    run(both())
    assert sent == [(TGT_GROUP, 20, 1030)]


@pytest.mark.parametrize("top, under", [(None, None), (19, 1030)])
def test_a_quote_of_another_chats_message_isnt_an_answer_to_ours(sent, top, under):
    """Its id is the other chat's: 19 and 40 here are other messages."""
    proc, _ = _processor(_Client(_message(19, post=3)), (3, SRC, 30, TGT), (40, GROUP, 400, TGT_GROUP))
    for id, quoted in ((20, 19), (21, 40)):
        comment = _message(id, reply_to=quoted, top=top)
        comment.reply_to.reply_to_peer_id = types.PeerChannel(1234)
        run(proc.new_message(GROUP, comment, "l"))
    assert sent == [(TGT_GROUP, 20, under), (TGT_GROUP, 21, under)]


@pytest.mark.parametrize("comment, tail", [(40, "?comment=400"), (41, "")])
def test_a_channel_posts_link_to_its_comment(comment, tail):
    proc, _ = _processor(_Client(), (3, SRC, 30, TGT), (40, GROUP, 400, TGT_GROUP))
    assert _rewritten(proc, _link(SRC, 3, f"?comment={comment}")) == _link(TGT, 30, tail)


def test_the_panels_pace_skips_comments_and_their_channel():
    from bot import configedit as ce

    history = {"full_history": True}
    data = {"directions": [
        {"from": [-1001], "to": [-1002], "past_mode": dict(history)},
        {"from": [-1003], "to": [-1004], "comments_of": -1001, "past_mode": dict(history)},
        {"from": [-1005], "to": [-1006], "past_mode": dict(history)},
    ]}
    assert ce.set_replay_pace(data, {"posts": 1, "minutes": 5}) == 1
    assert len(ce.replay_paces(data)) == 1
    ce.set_history(data, {"last_n": 10})
    assert ["drip" in d["past_mode"] for d in data["directions"]] == [False, False, True]
    # the paced direction is the mirror's, the comments and their channel — the replay's
    from bot.routers import replay

    assert not replay.drips(data)
    ce.add_direction(data, ["-1001"], ["-1007"], "copy", True)  # the channel once more
    ce.add_direction(data, ["-1008"], ["-1009"], "copy", True)
    assert ["drip" in d["past_mode"] for d in data["directions"][3:]] == [False, True]


def test_the_panel_says_why_a_channel_with_comments_has_no_pace():
    from bot import configedit as ce
    from bot import texts

    data = {"directions": [
        {"from": [-1001], "to": [-1002], "past_mode": {"full_history": True}},
        {"from": [-1003], "to": [-1004], "comments_of": -1001, "past_mode": {"full_history": True}},
    ]}
    with pytest.raises(ce.ConfigError) as e:
        ce.set_replay_pace(data, {"posts": 5, "minutes": 45})
    assert "Порциями не получится" in texts.config_error(e.value.code)


TGT2, TGT_GROUP2 = _id(2000000021), _id(2000000022)


@pytest.mark.parametrize("catching_up", [True, False])
def test_a_comment_repeating_its_post_doesnt_block_it(sent, monkeypatch, catching_up):
    """``dedup_hours``: one text — one turn, and the comment waits for the post."""
    monkeypatch.setattr(mirroring, "_CATCH_UP_LOOK_SEC", 0.01)
    text = "one and the same text, over twenty characters"
    proc, _ = _processor(_Client(_message(19, post=3)))
    proc = EventProcessor(
        chat_mapping={SRC: {TGT: [_cfg(dedup_hours=24)]},
                      GROUP: {TGT_GROUP: [_cfg(comments_of=SRC, dedup_hours=24)]}},
        database=proc._database, client=proc._client, logger=_LOG)
    proc.catching_up = {SRC} if catching_up else set()
    post = make_message(text, channel_id=utils.resolve_id(SRC)[0])
    post.id, post._chat = 3, SimpleNamespace(noforwards=False)

    async def channel():
        await proc.new_message(SRC, post, "l")
        proc.catching_up.discard(SRC)

    async def both():
        await asyncio.wait_for(asyncio.gather(
            proc.new_message(GROUP, _message(20, text, reply_to=19), "l"), channel()), 5)

    run(both())
    assert [(chat, id) for chat, id, _ in sent] == [(TGT, 3), (TGT_GROUP, 20)]


@pytest.mark.parametrize("url", [_link(SRC, 5), _link(TGT2, 50)])
def test_the_link_pass_keeps_a_link_to_the_channels_other_copy(url):
    """Post 5 is only in TGT2: the link to it there is right in TGT too."""
    source = make_message("link")
    source.id, source.entities = 10, [types.MessageEntityTextUrl(0, 4, url)]
    edits = []

    class Client:
        async def get_messages(self, entity, ids):
            if entity == SRC:
                return [source]
            return [types.Message(id=i, peer_id=utils.get_peer(TGT), message="link") for i in ids]

        async def edit_message(self, entity, message, text, formatting_entities, link_preview):
            edits.append(formatting_entities[0].url)

    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(10, SRC, 31, TGT), MirrorMessage(5, SRC, 50, TGT2)]))
    cfg = _cfg(past_mode=PastModeConfig(full_history=True, send_delay=0))
    run(past._edit_links_pass(Client(), db, {(SRC, TGT): [cfg]}, _LOG,
                              chat_mapping={SRC: {TGT: [cfg], TGT2: [_cfg()]}}))
    assert FALLBACK not in edits and set(edits) <= {_link(TGT2, 50)}


@pytest.mark.parametrize("channels, groups", [([TGT, TGT2], [TGT_GROUP, TGT_GROUP2]),
                                              ([TGT, TGT2], [TGT_GROUP]), ([TGT], [TGT_GROUP, TGT_GROUP2])])
def test_a_link_to_a_comment_with_several_copies_leads_to_the_post(channels, groups):
    """Which group is this channel's isn't known: no comment rather than another one."""
    proc, _ = _processor(_Client(), (3, SRC, 30, TGT), (40, GROUP, 400, groups[-1]))
    proc._chat_mapping = {SRC: {t: [_cfg()] for t in channels},
                          GROUP: {t: [_cfg(comments_of=SRC)] for t in groups}}
    assert _rewritten(proc, _link(SRC, 3, "?comment=40")) == _link(TGT, 30)


@pytest.mark.parametrize("replaying", [True, False])
def test_a_post_without_a_thread_is_waited_for_once(sent, monkeypatch, replaying):
    waits = []
    real = asyncio.sleep

    async def sleep(seconds):
        waits.append(seconds)
        await real(0)

    monkeypatch.setattr(mirroring, "_COMMENT_ROOT_WAITS", (0, 2, 5))
    client = _WithPosts(_message(19, post=3))
    if replaying:
        proc = _replaying(client, (3, SRC, 666, TGT), checkpoint=3)
    else:
        proc, _ = _processor(client, (3, SRC, 666, TGT))
    monkeypatch.setattr(mirroring.asyncio, "sleep", sleep)
    for id in (20, 21, 22):
        run(proc.new_message(GROUP, _message(id, reply_to=19), "l"))
    assert sent == [] and sum(waits) == 7


def test_a_resumed_last_n_of_comments_isnt_cut_by_their_roots(monkeypatch):
    """The root's row (19) isn't a copied comment: all the three are gone through."""
    cfg = _cfg(comments_of=SRC, past_mode=PastModeConfig(last_n=3, send_delay=0))
    mapping = {**MAPPING, GROUP: {TGT_GROUP: [cfg]}}
    seen = []

    class Client:
        async def get_messages(self, entity, limit=None, ids=None, **kw):
            return SimpleNamespace(total=3) if ids is None else None

        async def iter_messages(self, entity, min_id=0, **kw):
            for id in (20, 21, 22):
                if id > min_id:
                    yield _message(id)

    async def new_message(self, chat, message, link):
        seen.append(message.id)

    async def remaining(*a, **kw):
        return 2

    monkeypatch.setattr(EventProcessor, "new_message", new_message)
    monkeypatch.setattr(past, "_remaining", remaining)
    db = run(InMemoryDatabase())
    run(db.insert_batch([MirrorMessage(19, GROUP, 1030, TGT_GROUP), MirrorMessage(20, GROUP, 400, TGT_GROUP)]))
    run(db.set_past_mode_checkpoint(GROUP, TGT_GROUP, 20))
    run(past._replay_direction(Client(), db, GROUP, TGT_GROUP, [cfg], _LOG, chat_mapping=mapping))
    assert seen == [21, 22]


def test_a_replay_tries_again_when_the_posts_copy_isnt_in_our_group_yet(sent):
    """Copied a moment ago: Telegram is late, the comment isn't to be lost."""
    client = _WithPosts(_message(19, post=3), copied_at=datetime.now(timezone.utc))
    proc = _replaying(client, (3, SRC, 666, TGT), checkpoint=3)
    for _ in range(2):  # the second try waits as well
        with pytest.raises(MediaDownloadError) as e:
            run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
        assert e.value.message_id == 20
    run(proc._database.insert_batch([MirrorMessage(19, GROUP, 1030, TGT_GROUP)]))  # it came
    run(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
    assert sent == [(TGT_GROUP, 20, 1030)]


@pytest.mark.parametrize("catching_up", [True, False])
def test_an_answer_to_a_comment_on_its_way_goes_under_it(sent, monkeypatch, catching_up):
    monkeypatch.setattr(mirroring, "_CATCH_UP_LOOK_SEC", 0.01)
    monkeypatch.setattr(mirroring, "_COMMENT_ROOT_WAITS", (0.02, 0.02))
    proc, db = _processor(_Client(_message(19, post=3)))
    if catching_up:
        proc.catching_up = {SRC}
    else:
        run(db.insert_batch([MirrorMessage(3, SRC, 30, TGT)]))

    async def both():
        comment = asyncio.create_task(proc.new_message(GROUP, _message(20, reply_to=19), "l"))
        await asyncio.sleep(0)
        answer = asyncio.create_task(proc.new_message(GROUP, _message(21, reply_to=20, top=19), "l"))
        await asyncio.sleep(0.05)
        if catching_up:
            await db.insert_batch([MirrorMessage(3, SRC, 30, TGT)])
            proc.catching_up.discard(SRC)
        await asyncio.wait_for(asyncio.gather(comment, answer), 5)

    run(both())
    assert sent == [(TGT_GROUP, 20, 1030), (TGT_GROUP, 21, 5020)]


def test_a_deleted_post_doesnt_take_our_root_from_its_comments():
    """The donor's post goes from its group too; ours stays as long as our post does."""
    root = _message(1030)
    root.fwd_from = types.MessageFwdHeader(
        date=None, saved_from_peer=utils.get_peer(TGT), saved_from_msg_id=30, channel_post=30)
    copies = {1030: root, 400: _message(400)}
    deleted = []

    class Client:
        async def get_messages(self, entity, ids):
            assert entity == TGT_GROUP
            return [copies.get(i) for i in ids]

        async def delete_messages(self, entity, message_ids):
            deleted.append((entity, message_ids))

    proc, db = _processor(Client(), (19, GROUP, 1030, TGT_GROUP), (40, GROUP, 400, TGT_GROUP))
    run(proc.delete_message(GROUP, [19]))
    assert deleted == []
    run(proc.delete_message(GROUP, [19, 40]))
    assert deleted == [(TGT_GROUP, [400])]
    assert run(db.get_messages(19, GROUP)) and not run(db.get_messages(40, GROUP))
