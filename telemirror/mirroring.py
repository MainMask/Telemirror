import asyncio
import collections
import functools
import logging
import re
import time
from collections import Counter
from datetime import datetime, timezone
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Awaitable, Callable, Coroutine, Dict, List, Optional, Sequence, Set, Tuple, Union

from telethon import TelegramClient, errors, events, functions, utils
from telethon.tl import types

from telemirror.dedup import fingerprint
from telemirror.directions import DirectionConfig
from telemirror._patch import (
    forward_messages,
    send_file,
    send_message,
    set_album_event_timeout,
)
from telemirror.hints import EventAlbumMessage, EventLike, EventMessage
from telemirror.messagefilters import (
    MediaDownloadError,
    fetch_fresh_media,
    source_media_id,
    strict_media_mode,
)
from telemirror.messagefilters.base import FilterAction, FilterResult
from telemirror.messagefilters.messagefilters import takes_caption
from telemirror.misc import sdnotify, telegram_client
from telemirror.misc.links import private_message_link
from telemirror.misc.lrucache import LRUCache
from telemirror.misc.message_groups import iter_message_groups
from telemirror.misc.telegram_client import (
    FLOOD_ERRORS,
    cancel_and_await,
    connect_with_timeout,
    is_collapsed_server_error,
    logged_in,
)
from telemirror.misc.topics import topic_id_of
from telemirror.mixins import CopyEventMessage, UpdateEntitiesParams
from telemirror.failed import ALL, CLEAR, take_requests
from telemirror.notify import BotNotifier
from telemirror.outcomes import SENT, OutcomeSink, Outcomes
from telemirror.outcomes import current as current_outcomes
from telemirror.projects import live_seen_path, load_live_seen, save_chat_names, write_json
from telemirror.richmessage import (
    flat_parts, flatten, media_key, media_of, rewrite_urls, set_media, text_edits, text_parts, to_input,
)
from telemirror.sink import LiveSink
from telemirror.storage import LEFT_OUT, WITHOUT_FILE, Database, MirrorMessage


# Matches t.me/c/{peer_id}/{msg_id} (private) and t.me/{username}/{msg_id}
# (public), optionally with a forum-topic segment before the message id
# (t.me/c/{peer_id}/{topic_id}/{msg_id}), with or without a scheme, on the
# t.me / telegram.me / telegram.dog hosts. Trailing ?query or #fragment allowed.
_TG_MSG_LINK_RE = re.compile(
    r"(?:https?://)?(?:www\.)?(?:t\.me|telegram\.(?:me|dog))/"
    r"(?:c/(\d+)|([a-zA-Z][a-zA-Z0-9_]*))/(?:\d+/)?(\d+)(?:[?#][^\s]*)?$",
    re.IGNORECASE,
)
# How long a comment waits for its post to appear in our group (seconds, between looks).
_COMMENT_ROOT_WAITS = (0, 2, 5)
# A copy newer than this without a root: a replay waits for it, not skips the comment.
_COMMENT_ROOT_LATE_SEC = 300
# …and how often it looks whether the channel's missed posts are copied.
_CATCH_UP_LOOK_SEC = 5
# The discussion thread a link to a comment opens in (its root's id in the group).
_THREAD_RE = re.compile(r"[?&]thread=(\d+)")
# A channel post's link to its comment (the comment's id in the group).
_COMMENT_RE = re.compile(r"[?&]comment=(\d+)")
# `__resolve_tg_link_mirrors`' answer after a transient failure to resolve a
# username: no mirror known (the fallback link) for now only — told apart by
# identity from a post that has no mirror. Never mutated.
LINK_UNRESOLVED: Dict[Tuple[int, Optional[int]], Optional[MirrorMessage]] = {}

# Same order of magnitude as past_mode._FLOOD_RETRY_LIMIT. Safe to retry this many
# times only because the media itself is tracked in the DB *before* this loop runs
# (see `track_media` in new_message/new_album): a crash mid-retry can no longer
# cause the media to be resent, so waiting out a long FloodWait here just risks
# losing time, not correctness. A rich post's albums past the first
# (`_send_rich_to`) wait the same way, though not yet tracked: a stop deletes or
# tracks them, but a kill mid-wait (SIGKILL, OOM) leaves them to be sent again.
_TAIL_SEND_FLOOD_RETRY_LIMIT = 20
# flood_sleep_threshold=300 is fixed project-wide, so any FloodWaitError caught
# here already represents a wait >300s — and Telegram can return waits of
# hours. Cap each attempt's sleep so the worst case is bounded (retry_limit *
# this cap) instead of unbounded; a capped-short sleep still lets the retry
# loop recover from a flood that clears quickly.
_TAIL_SEND_MAX_SINGLE_WAIT_SEC = 60

# Telethon dispatches `events.Album` only this long after the album's last item
# (see `set_album_event_timeout`), while an edit/delete of an item is dispatched
# at once. An edit/delete that finds nothing in that window waits this long, once,
# for the album fan-out to start (after that, `_fanout_inflight` covers it).
_ALBUM_EVENT_DELAY_SEC = 1.01
_ALBUM_EVENT_GRACE_SEC = _ALBUM_EVENT_DELAY_SEC + 0.5
# Only an edit of an item posted this recently can be in that window; older ones
# (e.g. `_sync_broadcast_channel` catch-up edits) never wait. Allows clock skew.
_ALBUM_EDIT_RACE_WINDOW_SEC = 30

class _DedupTurn:
    """``EventProcessor._dedup_turn``: a fingerprint's lock and the fan-outs
    holding or waiting for it."""

    def __init__(self) -> None:
        self.lock = asyncio.Lock()
        self.users = 0


# Telegram's caption limit for an account without Premium, in UTF-16 code
# units (not Python codepoints — an emoji-heavy caption can be <=1024 Python
# chars while still exceeding it: surrogate pairs).
CAPTION_LIMIT = 1024


def caption_too_long(text: str) -> bool:
    return len(utils.add_surrogate(text)) > CAPTION_LIMIT


# What a re-uploading filter puts into `message.media` (`upload_file` handles,
# `InputMediaUploaded*`), as opposed to the source's own `MessageMedia*`.
_FILTER_UPLOAD_TYPES = (
    types.InputFile,
    types.InputFileBig,
    types.InputMediaUploadedPhoto,
    types.InputMediaUploadedDocument,
)


def _keep_filter_uploads(
    files: List[types.TypeMessageMedia], fresh: List[types.TypeMessageMedia]
) -> List[types.TypeMessageMedia]:
    """`fresh` for the album items that still carry source media, the current
    item for one a filter already re-uploaded (a stamp, a rename): an upload
    has no file_reference to go stale, and the source media would undo that
    filter."""
    return [
        old if isinstance(old, _FILTER_UPLOAD_TYPES) else new
        for old, new in zip(files, fresh, strict=True)
    ]


# Set while a caller sends a post again after a flood (the catch-up): the
# flood isn't recorded as the post's failure (``EventProcessor._recording``).
_floods_retried: ContextVar[bool] = ContextVar("telemirror_floods_retried", default=False)


def discussion_post_id(message: EventMessage, channel_id: int) -> Optional[int]:
    """The id of `channel_id`'s post Telegram put into its discussion group as
    this message (the root of the post's comments); None — a message of the
    group's own."""
    fwd = message.fwd_from
    if fwd is None or fwd.saved_from_peer is None or utils.get_peer_id(fwd.saved_from_peer) != channel_id:
        return None
    return fwd.saved_from_msg_id


def _answered_id(message: EventMessage, chat_id: int) -> Optional[int]:
    """The id in `chat_id` of the message this one answers; None — none, or it
    quotes a message of another chat (an id of that chat's)."""
    peer = getattr(message.reply_to, "reply_to_peer_id", None)
    return message.reply_to_msg_id if peer is None or utils.get_peer_id(peer) == chat_id else None


class PostNotCopiedYet(Exception):
    """A replay's comment (``comments_of``) of a post its channel's pass hasn't
    come to: that one goes on first (``telemirror.past``)."""


class SendLater(Exception):
    """Raised by an ``EventProcessor``'s ``before_send``: the post isn't to go
    now — its fan-out ends, nothing sent, and its caller tries it again later."""


class EventProcessor(CopyEventMessage, UpdateEntitiesParams):
    def __init__(
        self: "EventProcessor",
        chat_mapping: Dict[int, Dict[int, List[DirectionConfig]]],
        database: Database,
        client: TelegramClient,
        logger: logging.Logger,
        strict_media_errors: bool = False,
        sink: Optional[OutcomeSink] = None,
        live: Optional["EventProcessor"] = None,
        before_send: Optional[Callable[[], Awaitable[None]]] = None,
        on_too_big: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> None:
        """Message event processor

        Args:
            chat_mapping (`Dict[int, Dict[int, List[DirectionConfig]]]`): Chats mappings
            database (`Database`): Message IDs storage
            client (`TelegramClient`): Message sender client
            logger (`logging.Logger`): Logger
            strict_media_errors (`bool`): re-raise `MediaDownloadError` instead of
                logging and skipping. past_mode sets this so its retry wrapper
                re-runs from the checkpoint; the live mirror leaves it off and
                skips the message like any other filter failure.
            sink (`OutcomeSink`, optional): gets what became of each new post
                in each of its channels (the live mirror's counters and posts
                to copy again). With one, a channel the post didn't reach is
                its notice, not an error notice of its own.
            live (`EventProcessor`, optional): the live mirror's, when this one
                copies a drip's history beside it: their fan-outs in flight and
                dedup turns are one — an edit/delete of a post this one is
                sending waits for it, the same post from two sources goes once.
            before_send (optional): awaited before each send of a new post (past
                its skips and filters: what isn't sent isn't asked) — a drip's
                turn on the account (``telemirror.past.AccountPace``). It doesn't
                wait (the fan-out holds what the live mirror's share): not the
                post's turn — ``SendLater``.
            on_too_big (optional): given the link of a post sent without its
                file (over the upload limit) — a replay's notice: its warnings
                aren't sent to the admins, as the live mirror's are.
        """
        self._chat_mapping = chat_mapping
        self._sink = sink
        # The longest dedup_hours of any direction (0 — no direction dedups):
        # fingerprints older than it are pruned, at most once an hour — only
        # those of this mirror's dedup directions (the database is shared).
        # Not a comments' group's: comments repeat each other («+», «thanks»), and
        # one that repeats its post would hold the post's turn while waiting for it.
        dedup = [(source, target, c.dedup_hours) for source, targets in chat_mapping.items()
                 if not any(c.comments_of is not None for configs in targets.values() for c in configs)
                 for target, configs in targets.items() for c in configs if c.dedup_hours]
        self._dedup_max_hours = max((hours for _, _, hours in dedup), default=0)
        self._dedup_sources = sorted({source for source, _, _ in dedup})
        self._dedup_targets = sorted({target for _, target, _ in dedup})
        self._fingerprints_pruned_at = float("-inf")
        self._dedup_turns: Dict[str, _DedupTurn] = {}  # by fingerprint: see `_dedup_turn`
        self._database = database
        self._client = client
        self._logger = logger
        self._strict_media_errors = strict_media_errors
        self._before_send = before_send
        self._on_too_big = on_too_big
        # The account refused a rich post (RICH_MESSAGE_UNSUPPORTED: no Telegram
        # Premium) or had its big video cut, a big file left out: the next ones
        # go straight as regular posts, till a restart.
        self._rich_unsupported = False
        # Public t.me/<username> → Telethon peer id, resolved once per process.
        # Only successful resolutions are stored; a miss may become resolvable later.
        self._username_id_cache: LRUCache[str, int] = LRUCache(capacity=256)
        # (discussion group, message id) → `discussion_post_id` of that message.
        self._discussion_posts: LRUCache[Tuple[int, int], Optional[int]] = LRUCache(capacity=1024)
        # (source_chat_id, source_message_id) -> futures resolved once a
        # new_message/new_album fan-out for that message finishes. A list, not
        # a single future: a redelivered/duplicate update for the same message
        # id would otherwise overwrite an older, still in-flight registration,
        # letting a waiter miss it entirely. delete_message/edit_message await
        # every in-flight entry before reading the DB, so a source message
        # deleted/edited right after posting can't race a still-in-progress
        # fan-out into an orphaned/unedited copy.
        self._fanout_inflight: Dict[Tuple[int, int], List[asyncio.Future]] = {}
        if live is not None:
            self._fanout_inflight = live._fanout_inflight
            self._dedup_turns = live._dedup_turns
        # The tasks running those fan-outs: see `cancel_fanouts`.
        self._fanout_tasks: Set[asyncio.Task] = set()
        self._stopping = False  # see `stop`
        # Sources whose posts missed while the mirror was down are still to be
        # copied (``Mirroring._catch_up``): their posts' comments wait.
        self.catching_up: Set[int] = set()
        # A source's pins and unpins: one at a time, in their order.
        self._pin_locks: Dict[int, asyncio.Lock] = collections.defaultdict(asyncio.Lock)
        # (group, root, our group) whose root was waited for and didn't come:
        # the next comments under it look, but don't wait.
        self._rootless: Set[Tuple[int, int, int]] = set()

    @asynccontextmanager
    async def _track_fanout(
        self: "EventProcessor", keys: List[Tuple[int, int]]
    ) -> AsyncIterator[None]:
        done_future: asyncio.Future = asyncio.get_running_loop().create_future()
        for key in keys:
            self._fanout_inflight.setdefault(key, []).append(done_future)
        task = asyncio.current_task()
        assert task is not None  # a coroutine runs in a task
        self._fanout_tasks.add(task)
        try:
            yield
        finally:
            self._fanout_tasks.discard(task)
            for key in keys:
                bucket = self._fanout_inflight.get(key)
                if bucket is not None:
                    bucket.remove(done_future)
                    if not bucket:
                        self._fanout_inflight.pop(key, None)
            done_future.set_result(None)

    def stop(self: "EventProcessor") -> None:
        """The mirror stops: a fan-out not sending yet doesn't start — an album
        Telethon dispatches late, a dedup turn handed over by a cancelled one.
        It's cut off («зеркало остановилось»), not failed on the closed client."""
        self._stopping = True

    def _stopped(self: "EventProcessor") -> None:
        if self._stopping:
            raise asyncio.CancelledError

    async def cancel_fanouts(self: "EventProcessor") -> None:
        """The mirror stops: the fan-outs still under way, cancelled and waited
        for — their outcomes («зеркало остановилось») reach the sink before it's
        written. ``client.disconnect()`` cancels only the update tasks Telethon
        tracks, and an album comes from a task of its own (``AlbumHack``).
        All cancelled first: one cancelled alone would hand its dedup turn to
        the next, which would start sending through the closed client."""
        tasks = list(self._fanout_tasks)
        for task in tasks:
            task.cancel()
        for task in tasks:
            await cancel_and_await(task)

    def _fingerprint(
        self: "EventProcessor", chat_id: int, messages: List[EventMessage]
    ) -> Optional[str]:
        """The post's fingerprint — only from a source with a dedup direction."""
        return fingerprint(messages) if chat_id in self._dedup_sources else None

    @asynccontextmanager
    async def _dedup_turn(
        self: "EventProcessor", fp: Optional[str]
    ) -> AsyncIterator[None]:
        """``dedup_hours``: posts with the same fingerprint fan out one at a
        time — each update is its own task, and the fingerprint is remembered
        only after the send, so two sources posting the same at once both
        passed the check. The second one's check now sees what the first sent
        (or, if it failed, sends it)."""
        if fp is None:
            yield
            return
        turn = self._dedup_turns.setdefault(fp, _DedupTurn())
        turn.users += 1
        try:
            async with turn.lock:
                yield
        finally:
            turn.users -= 1
            if not turn.users:
                del self._dedup_turns[fp]

    async def _await_fanouts(
        self: "EventProcessor", chat_id: int, message_ids: List[int]
    ) -> None:
        """Wait for every in-flight new_message/new_album fan-out of these
        source messages (see `_fanout_inflight`)."""
        pending = {
            future
            for mid in message_ids
            for future in self._fanout_inflight.get((chat_id, mid), [])
        }
        if pending:
            # shield: these futures are shared with the fan-out (and other
            # waiters) — this waiter being cancelled must not cancel them.
            await asyncio.gather(*(asyncio.shield(f) for f in pending))

    async def _after_fanouts(
        self: "EventProcessor", chat_id: int, message_ids: List[int]
    ) -> None:
        """A fan-out of these messages starts once none is under way: the live
        update and the catch-up (``Mirroring._catch_up``) of one post, a
        redelivered update — the later one's check (``already_mirrored``)
        sees what the first sent. None left: the caller's ``_track_fanout``
        registers it with no wait in between."""
        while any(self._fanout_inflight.get((chat_id, mid)) for mid in message_ids):
            await self._await_fanouts(chat_id, message_ids)

    @property
    def logger(self: "EventProcessor") -> logging.Logger:
        """Read-only access for callers that hold an `EventProcessor` but
        aren't one themselves (e.g. `EventHandlers.on_private_message`)."""
        return self._logger

    @staticmethod
    def __handle_exceptions(fn):
        @functools.wraps(fn)
        async def wrapper(self: "EventProcessor", *args, **kw):
            try:
                return await fn(self, *args, **kw)
            except (*FLOOD_ERRORS, MediaDownloadError, SendLater, PostNotCopiedYet):
                # >threshold FloodWait, or (past_mode only, via strict_media_mode)
                # a media download that outlived its retries, or a drip's post
                # or a comment not to go yet: reach past_mode, so the checkpoint isn't
                # advanced past the message.
                raise
            except Exception as e:
                outcomes = current_outcomes.get()
                # A new post's fan-out broken off: with a sink, its «❗ Не
                # скопировано» notice tells the admins (with this error as the
                # reason) — not a second notice of this log line's own.
                told_by_sink = outcomes is not None and self._sink is not None
                self._logger.error(e, exc_info=True, extra={"notice": not told_by_sink})
                if outcomes is not None:
                    outcomes.error = e

        return wrapper

    @asynccontextmanager
    async def _recording(
        self: "EventProcessor", chat_id: int, ids: List[int], link: str
    ) -> AsyncIterator[None]:
        """A new post's fan-out: its `Outcomes` (``current_outcomes`` while it
        runs), handed to the sink at the end — however it ends, but for a flood
        its caller sends it again after (``_floods_retried``)."""
        outcomes = Outcomes()
        token = current_outcomes.set(outcomes)
        error: Optional[BaseException] = None
        try:
            yield
        except BaseException as e:
            error = e
            raise
        finally:
            current_outcomes.reset(token)
            outcomes.finish(error)
            # a flood its caller waits out and sends it again after: not a failure
            if self._sink is not None and not (isinstance(error, FLOOD_ERRORS) and _floods_retried.get()):
                try:
                    self._sink.record(chat_id, ids, link, outcomes)
                except Exception as e:  # noqa: BLE001 - the records never break the mirror
                    self._logger.error(
                        f"Could not record the outcome of {link}: {type(e).__name__}: {e}"
                    )
            if outcomes.noted and any(t.state == SENT for t in outcomes.targets):
                self._logger.warning(
                    f"{link} скопирован без файла: он больше 2 ГБ, без Premium его не отправить. "
                    "Добавьте файл вручную."
                )
                if self._on_too_big is not None:
                    await self._on_too_big(link)

    async def _is_repeat(
        self: "EventProcessor", fp: Optional[str], outgoing_chat: int, config: DirectionConfig,
        chat_id: int, original_ids: List[int],
    ) -> bool:
        """``dedup_hours``: the target already got this post from another source
        post lately. A lookup failure isn't a repeat (better twice than lost)."""
        if not config.dedup_hours or fp is None:
            return False
        try:
            return await self._database.seen_fingerprint(
                outgoing_chat, config.to_topic_id, fp, int(time.time() - config.dedup_hours * 3600),
                chat_id, original_ids,
            )
        except Exception as e:
            self._logger.warning(f"Could not check for a repeat: {type(e).__name__}: {e}")
            return False

    async def _remember_sent(
        self: "EventProcessor", fp: Optional[str], outgoing_chat: int, config: DirectionConfig,
        chat_id: int, original_ids: List[int],
    ) -> None:
        """Under each of the post's ids (an album's items): what the channel
        lost only when the whole copy is deleted (``_forget_sent``)."""
        if not config.dedup_hours or fp is None:
            return
        now = time.time()
        try:
            await self._database.remember_fingerprint(
                outgoing_chat, config.to_topic_id, fp, chat_id, original_ids, int(now)
            )
            if now - self._fingerprints_pruned_at >= 3600:
                self._fingerprints_pruned_at = now
                await self._database.prune_fingerprints(
                    int(now - self._dedup_max_hours * 3600), self._dedup_sources, self._dedup_targets
                )
        except Exception as e:
            self._logger.warning(f"Could not remember a sent post: {type(e).__name__}: {e}")

    def _target_failed(
        self: "EventProcessor", message: str, reason: str, exc_info: bool = False
    ) -> None:
        """The channel the fan-out is at won't get the post: log it, and give
        the reason to its `Outcomes`. With a sink, the sink's notice tells the
        admins (not this log line's own)."""
        if (outcomes := current_outcomes.get()) is not None:
            outcomes.fail(reason)
        self._logger.error(message, exc_info=exc_info, extra={"notice": self._sink is None})

    async def _resolve_username_to_channel_id(
        self: "EventProcessor",
        username: str,
        source_chat_id: int,
        message: EventMessage,
    ) -> int:
        """Resolve t.me username to Telethon peer ID; fast-path if it's the
        source channel. `get_entity` errors propagate — the caller decides
        what each kind of failure means for the link."""
        source_chat = getattr(message, "_chat", None)
        source_username = getattr(source_chat, "username", None)
        if source_username and source_username.lower() == username.lower():
            return source_chat_id
        key = username.lower()
        cached = self._username_id_cache.get(key)
        if cached is not None:
            return cached
        entity = await self._client.get_entity(username)
        channel_id = utils.get_peer_id(entity)
        self._username_id_cache[key] = channel_id
        return channel_id

    async def _try_rewrite_tg_link(
        self: "EventProcessor",
        url: str,
        source_chat_id: int,
        message: EventMessage,
        outgoing_chat: int,
        fallback_link_url: Optional[str] = None,
        link_cache: Optional[dict] = None,
        to_topic_id: Optional[int] = None,
    ) -> Optional[str]:
        """Rewrite a t.me message URL to `outgoing_chat`'s own mirror
        equivalent, or return None.

        The DB lookup + entity fetch behind this depends only on ``url``, not
        on `outgoing_chat`/`to_topic_id`/`fallback_link_url` — see
        `__resolve_tg_link_mirrors` — so a per-event ``link_cache`` dict lets
        one message's links be resolved once instead of once per target/config,
        while still returning each target's own mirror rather than
        whichever target happened to be resolved first. ``to_topic_id`` is the
        current fan-out target's own topic (``config.to_topic_id``), used to
        pick the right mirror when the referenced channel holds more than one.
        """
        if link_cache is not None and url in link_cache:
            mirrors_by_channel = link_cache[url]
        else:
            mirrors_by_channel = await self.__resolve_tg_link_mirrors(
                url, source_chat_id, message
            )
            if link_cache is not None:
                link_cache[url] = mirrors_by_channel
        if mirrors_by_channel is None:
            return None
        mirror = self._with_legacy_topic_fallback(
            mirrors_by_channel, outgoing_chat, to_topic_id
        )
        if mirror is None:
            # Not in this topic: the copy in another one of the channel, else in
            # another channel — the only one there, never one of several.
            here = [mm for (channel, _), mm in mirrors_by_channel.items() if channel == outgoing_chat]
            here = here or list(mirrors_by_channel.values())
            mirror = here[0] if len(here) == 1 else None
        if mirror is None:
            return fallback_link_url
        link = private_message_link(mirror.mirror_channel, mirror.mirror_id)
        if thread := _THREAD_RE.search(url):
            try:
                root = await self._linked_comment_root(
                    mirror.original_channel, int(thread.group(1)), mirror.mirror_channel
                )
            except Exception as e:
                self._logger.warning(f"[Link rewrite]: no thread found for {url}: {type(e).__name__}: {e}")
                if link_cache is not None:
                    link_cache[url] = LINK_UNRESOLVED
                return fallback_link_url
            if root is not None:
                link = f"{link}?thread={root}"
        elif comment := _COMMENT_RE.search(url):
            copy_id = await self._comment_copy(mirror.original_channel, int(comment.group(1)))
            if copy_id is not None:
                link = f"{link}?comment={copy_id}"
        return link

    async def _comment_copy(self: "EventProcessor", channel_id: int, comment_id: int) -> Optional[int]:
        """Our copy of `comment_id`, a comment of `channel_id`'s (``comments_of``).
        With several copies of the channel or of its group: None — which group
        is which channel's isn't known here, and the id would be another comment's."""
        if len(self._chat_mapping.get(channel_id, {})) > 1:
            return None
        for group_id, targets in self._chat_mapping.items():
            groups = {t for t, configs in targets.items() if any(c.comments_of == channel_id for c in configs)}
            if len(groups) == 1:
                ids = [m.mirror_id for m in await self._database.get_messages(comment_id, group_id)
                       if m.mirror_channel in groups]
                return min(ids, default=None)
        return None

    async def _comment_root(
        self: "EventProcessor", group_id: int, message_id: int, outgoing_chat: int, channel_id: int
    ) -> Tuple[Optional[int], Optional[int]]:
        """``comments_of``: for `message_id` of the discussion group `group_id` —
        its copy in `outgoing_chat`, the root our comments go under (None — no
        copy), and, with no copy, the id of `channel_id`'s post it is (None — it
        isn't one).
        Telegram puts the post's copy into its channel's group itself: found
        once, then kept as the message's mirror."""
        rows = [m for m in await self._database.get_messages(message_id, group_id)
                if m.mirror_channel == outgoing_chat]
        if rows:
            return min(m.mirror_id for m in rows), None
        key = (group_id, message_id)
        if key not in self._discussion_posts:
            message = await self._client.get_messages(group_id, ids=message_id)
            self._discussion_posts[key] = message and discussion_post_id(message, channel_id)
        post_id = self._discussion_posts[key]
        if post_id is None:
            return None, None
        targets = self._chat_mapping.get(channel_id, {})
        copies = [m for m in await self._database.get_messages(post_id, channel_id) if m.mirror_channel in targets]
        for copy in sorted(copies, key=lambda m: m.mirror_id):
            try:
                found = await self._client(functions.messages.GetDiscussionMessageRequest(
                    peer=copy.mirror_channel, msg_id=copy.mirror_id,
                ))
            except errors.MsgIdInvalidError:  # no comments: not a post of a channel with a group
                continue
            ids = [m.id for m in found.messages if utils.get_peer_id(m.peer_id) == outgoing_chat]
            if ids:
                root = min(ids)  # an album's first item
                await self._database.insert_batch([MirrorMessage(message_id, group_id, root, outgoing_chat)])
                return root, None
        return None, post_id

    async def _comment_reply_to(
        self: "EventProcessor", group_id: int, comment: EventMessage, outgoing_chat: int, channel_id: int
    ) -> Tuple[Optional[int], bool]:
        """What our copy of `comment` answers when the message it answers has no
        copy: the root of its post's comments. And whether the comment goes at
        all: not when the post has no copy. One on its way is waited for; one a
        replay hasn't come to — ``PostNotCopiedYet``."""
        root_id = getattr(comment.reply_to, "reply_to_top_id", None) or _answered_id(comment, group_id)
        if root_id is None:
            return None, True
        root, post_id = await self._comment_root(group_id, root_id, outgoing_chat, channel_id)
        if root is not None or post_id is None:
            return root, True
        while channel_id in self.catching_up:
            await asyncio.sleep(_CATCH_UP_LOOK_SEC)
        key = (group_id, root_id, outgoing_chat)
        for wait in _COMMENT_ROOT_WAITS[:1] if key in self._rootless else _COMMENT_ROOT_WAITS:
            await self._await_fanouts(channel_id, [post_id])
            if self._strict_media_errors and not await self._database.get_messages(post_id, channel_id):
                break  # a replay: nothing is on its way
            await asyncio.sleep(wait)  # Telegram puts our post into our group a moment later
            root, _ = await self._comment_root(group_id, root_id, outgoing_chat, channel_id)
            if root is not None:
                return root, True
        else:
            if self._strict_media_errors and key not in self._rootless \
                    and await self._just_copied(channel_id, post_id):
                # a replay: tried again later, as any failed lookup
                raise LookupError("our copy of the post isn't in our group yet")
            self._rootless.add(key)
        if self._strict_media_errors:  # a replay
            for target, configs in self._chat_mapping.get(channel_id, {}).items():
                past = next((c.past_mode for c in configs if c.past_mode is not None), None)
                if past is None or past.last_n is not None:
                    continue  # its pass won't go that far
                if (await self._database.get_past_mode_checkpoint(channel_id, target) or 0) >= post_id:
                    continue  # gone through: filtered out
                post = await self._client.get_messages(channel_id, ids=post_id)
                since = past.since_date
                if since is not None and since.tzinfo is None:
                    since = since.replace(tzinfo=timezone.utc)  # as Telethon reads it
                if post and (since is None or post.date >= since):
                    raise PostNotCopiedYet(f"{private_message_link(channel_id, post_id)} isn't copied yet")
        return None, False

    async def _just_copied(self: "EventProcessor", channel_id: int, post_id: int) -> bool:
        """Is a copy of the post so new that Telegram may still put it into our group."""
        for mirror in await self._database.get_messages(post_id, channel_id):
            copy = await self._client.get_messages(mirror.mirror_channel, ids=mirror.mirror_id)
            if copy and time.time() - copy.date.timestamp() < _COMMENT_ROOT_LATE_SEC:
                return True
        return False

    async def _without_roots(
        self: "EventProcessor", group_id: int, outgoing_chat: int, mirror_ids: List[int]
    ) -> List[int]:
        """`mirror_ids` to delete in `outgoing_chat` but our posts Telegram put
        there (``comments_of``): the comments hang on them, and they go with
        the post in our channel."""
        channels = {target for c in self._chat_mapping[group_id][outgoing_chat] if c.comments_of is not None
                    for target in self._chat_mapping.get(c.comments_of, {})}
        if not channels:
            return mirror_ids
        copies = await self._client.get_messages(outgoing_chat, ids=mirror_ids)
        roots = {m.id for m in copies if m and any(discussion_post_id(m, ch) is not None for ch in channels)}
        return [i for i in mirror_ids if i not in roots]

    async def _linked_comment_root(
        self: "EventProcessor", group_id: int, message_id: int, outgoing_chat: int
    ) -> Optional[int]:
        """`_comment_root` of a link's: None too when `group_id` isn't a
        ``comments_of`` source of `outgoing_chat`. Telegram's errors propagate:
        for now only (``LINK_UNRESOLVED``), not «no copy»."""
        for config in self._chat_mapping.get(group_id, {}).get(outgoing_chat, []):
            if config.comments_of is not None:
                return (await self._comment_root(
                    group_id, message_id, outgoing_chat, config.comments_of
                ))[0]
        return None

    async def __resolve_tg_link_mirrors(
        self: "EventProcessor",
        url: str,
        source_chat_id: int,
        message: EventMessage,
    ) -> Optional[Dict[Tuple[int, Optional[int]], Optional[MirrorMessage]]]:
        """Resolve a t.me message URL to its known mirrors, one per
        (target channel, target topic) pair; None for a pair with an ambiguous one.

        Returns ``None`` when the URL isn't a recognized t.me message link,
        its username doesn't exist, or the referenced channel is a public one
        with no configured mirror targets, or a target itself — in each case
        every fan-out target must leave the link untouched regardless of
        ``fallback_link_url``. A private channel that isn't mirrored: an empty
        map (the fallback) — only its own members could open the link.
        Otherwise returns a (possibly empty)
        ``{(mirror_channel, mirror_topic_id): MirrorMessage}`` map (empty
        after a transient username-resolution failure): a target/topic pair
        missing from it (not mirrored there, or reached via more than one
        still-ambiguous mirror — see `_unambiguous_mirror_per_channel`)
        falls back to
        ``fallback_link_url`` for that target instead of guessing another
        target's mirror.
        """
        m = _TG_MSG_LINK_RE.match(url)
        if not m:
            return None
        peer_id_str, username, msg_id_str = m.group(1), m.group(2), m.group(3)
        msg_id = int(msg_id_str)

        if peer_id_str:
            # t.me/c/{peer_id}/{msg_id} — private/supergroup channel
            referenced_channel_id = utils.get_peer_id(
                types.PeerChannel(int(peer_id_str))
            )
        else:
            # t.me/{username}/{msg_id} — public channel
            try:
                referenced_channel_id = await self._resolve_username_to_channel_id(
                    username, source_chat_id, message
                )
            except (
                errors.UsernameNotOccupiedError, errors.UsernameInvalidError, ValueError,
            ) as e:
                if is_collapsed_server_error(e):
                    # Transient, not a missing username — use the fallback.
                    self._logger.debug(
                        f"[Link rewrite]: couldn't resolve @{username}, fallback "
                        f"link used: {type(e).__name__}: {e}"
                    )
                    return LINK_UNRESOLVED
                # The username doesn't exist (typically a deleted/renamed
                # channel; Telethon's get_entity reports "not occupied" as a
                # ValueError). Leave the link untouched, like one to a channel
                # that resolves but isn't mirrored: a fallback here would hide
                # a blacklisted t.me/<name>/<id> from SkipWithUrlFilter, which
                # runs after this rewrite.
                self._logger.debug(
                    f"[Link rewrite]: @{username} doesn't exist, link left as is: "
                    f"{type(e).__name__}: {e}"
                )
                return None
            except FLOOD_ERRORS as e:
                # Transient: it may well be a mirrored donor — don't show its
                # link, use the fallback.
                self._logger.warning(
                    f"[Link rewrite]: flood-wait resolving @{username} ({e}); "
                    "fallback link used"
                )
                return LINK_UNRESOLVED
            except Exception as e:
                # Transient too (network/server error): same as flood-wait.
                self._logger.debug(
                    f"[Link rewrite]: couldn't resolve @{username}, fallback link "
                    f"used: {type(e).__name__}: {e}"
                )
                return LINK_UNRESOLVED

        # Find configured targets for the referenced source channel
        target_map = self._chat_mapping.get(referenced_channel_id, {})
        if not target_map:
            ours = any(referenced_channel_id in targets for targets in self._chat_mapping.values())
            return None if username or ours else {}

        mirrors = await self._database.get_messages(msg_id, referenced_channel_id)
        candidates = [mm for mm in mirrors if mm.mirror_channel in target_map]
        if not candidates:
            # A topic's link: its first message isn't copied, the topic is ours.
            candidates = [
                MirrorMessage(msg_id, referenced_channel_id, c.to_topic_id, target, c.to_topic_id, msg_id)
                for target, configs in target_map.items() for c in configs
                if c.from_topic_id == msg_id and c.to_topic_id is not None
            ]
        if not candidates:
            for target in target_map:
                try:
                    root = await self._linked_comment_root(referenced_channel_id, msg_id, target)
                except Exception as e:
                    self._logger.warning(f"[Link rewrite]: couldn't look {url} up: {type(e).__name__}: {e}")
                    return LINK_UNRESOLVED
                if root is not None:
                    candidates.append(MirrorMessage(msg_id, referenced_channel_id, root, target))
        slots: Dict[Tuple[int, Optional[int]], Optional[MirrorMessage]] = {
            (mm.mirror_channel, mm.mirror_topic_id): None for mm in candidates
        }
        slots.update(self._unambiguous_mirror_per_channel(candidates))
        return slots

    async def _rewrite_links(
        self: "EventProcessor",
        message: EventMessage,
        source_chat_id: int,
        outgoing_chat: int,
        fallback_link_url: Optional[str] = None,
        link_cache: Optional[dict] = None,
        to_topic_id: Optional[int] = None,
    ) -> None:
        """Rewrite t.me message links in entities to point to `outgoing_chat`'s
        own mirrors.

        ``link_cache`` (optional): a per-event dict that memoizes link
        resolution across the fan-out; see `_try_rewrite_tg_link` — it's
        target-independent, so it's safe to share across every `outgoing_chat`
        this is called with for the same source event. ``to_topic_id`` is the
        current target's own topic (``config.to_topic_id``).
        """
        if message.rich_message is not None:
            # A rich post's links are in its blocks (it has no entities).
            await rewrite_urls(message.rich_message.blocks, lambda url: self._try_rewrite_tg_link(
                url, source_chat_id, message, outgoing_chat, fallback_link_url, link_cache, to_topic_id,
            ))
            return
        if not message.entities:
            return

        has_url_entity = any(
            isinstance(e, types.MessageEntityUrl) for e in message.entities
        )
        surrogate_text = utils.add_surrogate(message.message or "") if has_url_entity else None

        for entity in message.entities:
            if isinstance(entity, types.MessageEntityTextUrl):
                new_url = await self._try_rewrite_tg_link(
                    entity.url, source_chat_id, message, outgoing_chat,
                    fallback_link_url, link_cache, to_topic_id,
                )
                if new_url is not None:
                    entity.url = new_url

            elif isinstance(entity, types.MessageEntityUrl):
                if not surrogate_text:
                    continue
                old_url = utils.del_surrogate(
                    surrogate_text[entity.offset : entity.offset + entity.length]
                )
                new_url = await self._try_rewrite_tg_link(
                    old_url, source_chat_id, message, outgoing_chat,
                    fallback_link_url, link_cache, to_topic_id,
                )
                if new_url is not None:
                    new_surrogate = utils.add_surrogate(new_url)
                    surrogate_text = (
                        surrogate_text[: entity.offset]
                        + new_surrogate
                        + surrogate_text[entity.offset + entity.length :]
                    )
                    diff = len(new_surrogate) - entity.length
                    self.update_entities_params(
                        message.entities,
                        entity.offset,
                        entity.offset + entity.length,
                        diff,
                    )

        if surrogate_text:
            message.message = utils.del_surrogate(surrogate_text)

    async def _filter(
        self: "EventProcessor", config: DirectionConfig, entity, event_type, outgoing_chat: int,
        kept_media: Optional[list] = None,
    ) -> FilterResult:
        """``config.filters`` on `entity`. A rich post's photos and documents
        go through them along with it, as an album's items (one media each):
        the stamp, the re-upload of protected media, the renaming are theirs
        as a regular post's, and a skip of any item skips the post. Its
        re-uploaded ones are then put in its blocks (`_put_rich_media`).
        Its text (`richmessage.flatten`) is given it first: the text filters
        (a footer, a replacement…) change it as a regular post's, for the
        regular post it's sent as without Telegram Premium. `kept_media`: its
        copy's photos and documents (an edit's, the post's being the same):
        put in its blocks as they are, its own not filtered."""
        rich = None if isinstance(entity, list) else entity.rich_message
        if rich is not None:
            entity.message, entity.entities = flatten(rich)
        if rich is not None and kept_media is not None and len(kept_media) == len(media_of(rich)):
            action, post = await config.filters.process(entity, event_type)
            assert not isinstance(post, list)  # one message in, one out
            if action is FilterAction.CONTINUE:
                set_media(post.rich_message, kept_media)
            return FilterResult(action, post)
        if rich is None or not (rich.photos or rich.documents):
            return await config.filters.process(entity, event_type)
        items = [entity]
        for media in media_of(rich):
            item = self.copy_message(entity)
            item.message, item.entities, item.rich_message, item.media = "", None, None, media
            items.append(item)
        action, items = await config.filters.process(items, event_type)
        post = items[0]
        if action is FilterAction.CONTINUE:
            await self._put_rich_media(post.rich_message, [i.media for i in items[1:]], outgoing_chat)
        return FilterResult(action, post)

    async def _put_rich_media(
        self: "EventProcessor", rich: types.RichMessage, media: list, outgoing_chat: int
    ) -> None:
        """`rich`'s photos and documents by their filtered `media`: one a
        filter re-uploaded (an ``upload_file`` handle, ``InputMediaUploaded*``)
        is made a photo/document first — a rich post takes only those. A big
        video cut into parts (a list: no Telegram Premium, so the post goes as
        a regular one): the first in its block, the next after it in ``documents``.
        None — a file too big to send (no Premium either): left out."""
        files = []
        rest: Dict[int, list] = {}  # a first part's id → the next parts
        for m in media:
            if isinstance(m, list):
                self._rich_unsupported = True
                m, *others = [
                    (await self._client(functions.messages.UploadMediaRequest(peer=outgoing_chat, media=part))).document
                    for part in m
                ]
                rest[m.id] = others
                files.append(m)
                continue
            if m is None:
                self._rich_unsupported = True
                files.append(types.DocumentEmpty(id=0))
                continue
            if isinstance(m, types.MessageMediaPhoto):
                files.append(m.photo)
                continue
            if isinstance(m, types.MessageMediaDocument):
                files.append(m.document)
                continue
            if isinstance(m, (types.InputFile, types.InputFileBig)):
                m = types.InputMediaUploadedPhoto(file=m)
            uploaded = await self._client(functions.messages.UploadMediaRequest(peer=outgoing_chat, media=m))
            files.append(uploaded.photo if isinstance(uploaded, types.MessageMediaPhoto) else uploaded.document)
        set_media(rich, files)
        rich.documents = [f for d in rich.documents for f in (d, *rest.get(d.id, []))]

    def _matches_from_topic(
        self: "EventProcessor", config: DirectionConfig, message: EventMessage
    ) -> bool:
        """True if `message`'s incoming topic matches `config.from_topic_id`
        (or `config` isn't topic-scoped).

        message: topic_id = message.reply_to.reply_to_msg_id
        reply:   topic_id = message.reply_to.reply_to_top_id
        general topic: topic_id = 1
        """
        if config.from_topic_id is None:
            return True
        return config.from_topic_id == topic_id_of(message)

    def _restricted_content_blocks(
        self: "EventProcessor",
        config: DirectionConfig,
        restricted_saving_content: bool,
        chat_id: int,
        outgoing_chat: int,
    ) -> bool:
        """True (after logging) if `config` can't carry a `noforwards` source:
        forward mode can't bypass the restriction, and a filter chain that
        doesn't re-upload the media can't either. Shared by new_message and
        new_album.
        """
        blocked = restricted_saving_content and (
            not config.filters.restricted_content_allowed or config.mode == "forward"
        )
        if not blocked:
            return False
        self._logger.warning(
            f"Forwards from channel#{chat_id} "
            f"with `restricted saving content` "
            f"enabled to channel#{outgoing_chat} are not supported."
        )
        return True

    @staticmethod
    def _with_legacy_topic_fallback(mapping: dict, channel: int, topic_id: Optional[int]):
        """Look up `(channel, topic_id)`, falling back to `(channel, None)`
        — a pre-`mirror_topic_id` row with no recorded topic — when the
        topic-specific slot is missing. Without this, every mirror created
        before that column existed would silently stop being found by any
        topic-scoped direction the moment it ships (duplicate resends from
        the dedup guard, degraded reply-chains, un-rewritten links), until
        that row happens to be replaced. `mapping` may be a dict (returns
        the value) or the membership itself is checked by the caller via
        `in` on the *keys* — see the two calling shapes below.
        """
        found = mapping.get((channel, topic_id))
        if found is None and topic_id is not None:
            found = mapping.get((channel, None))
        return found

    @staticmethod
    def _configs_to_try_for_topic(
        configs: List[DirectionConfig],
        source_topic_id: Optional[int],
        mirror_topic_id: Optional[int],
        is_disabled: Callable[[DirectionConfig], bool],
    ) -> List[DirectionConfig]:
        """Ordered candidates for a mirror row with this `(source_topic_id,
        mirror_topic_id)` pair: an exact match on both is authoritative and
        the *only* candidate — that config's own decision (disabled, or its
        filter discarding/flooding) is final, since we know precisely which
        config produced the row. `mirror_topic_id` alone isn't enough: two
        directions can share the same destination topic (e.g. both
        `to_topic_id=None` for a non-forum target) while differing in
        `from_topic_id`, so `source_topic_id` (the row's own
        `DirectionConfig.from_topic_id`) disambiguates them. Falls back to
        every non-disabled config in `configs`, in list order, for a legacy
        row with no recorded topic or a topic-scoped direction that's since
        been removed from config — this project's behavior before either
        topic column existed, where it's genuinely unknown which config
        produced the row, so each is tried in turn. Used by
        `edit_message`/`delete_message`.
        """
        for c in configs:
            if c.from_topic_id == source_topic_id and c.to_topic_id == mirror_topic_id:
                return [c]
        return [c for c in configs if not is_disabled(c)]

    @staticmethod
    def _config_for_topic(
        configs: List[DirectionConfig],
        source_topic_id: Optional[int],
        mirror_topic_id: Optional[int],
        is_disabled: Callable[[DirectionConfig], bool],
    ) -> Optional[DirectionConfig]:
        """Single-candidate convenience wrapper for `delete_message`, which
        has no filter/discard concept to retry against (only
        `disable_delete`, already excluded by the fallback in
        `_configs_to_try_for_topic`) — see that method for the full
        rationale. `edit_message` uses `_configs_to_try_for_topic` directly
        so it can retry a sibling config when the fallback's first candidate
        discards or floods.
        """
        candidates = EventProcessor._configs_to_try_for_topic(
            configs, source_topic_id, mirror_topic_id, is_disabled
        )
        return candidates[0] if candidates else None

    def _already_mirrored_skip(
        self: "EventProcessor",
        kind_label: str,
        link: str,
        outgoing_chat: int,
        config: DirectionConfig,
        already_mirrored: Counter,
    ) -> bool:
        """True (after logging) if `outgoing_chat` already holds a mirror of
        this source produced by `config` specifically (its own
        `(from_topic_id, to_topic_id)` pair) and it's safe to skip
        re-sending. Checked per-config: two configs sharing an `outgoing_chat`
        are judged independently instead of either both skipping or both
        re-sending — including two configs that share a destination topic but
        differ in `from_topic_id`, which `mirror_topic_id` alone couldn't
        tell apart (see `_config_for_topic`). Falls back to a pre-migration
        `(outgoing_chat, None, None)` row, the same idea as
        `_with_legacy_topic_fallback` but counted on a wider tuple rather
        than a dict lookup, so it isn't reused here. Each such fallback row
        is consumed (its count decremented) when some config claims it: it's
        genuinely unknown which config produced it, so one row justifies
        skipping exactly one config — N untagged rows (e.g. one per topic of a
        forum mirrored before the topic columns existed) cover up to N
        configs, not just the first, and never more. Shared by new_message
        and new_album.
        """
        key = (outgoing_chat, config.from_topic_id, config.to_topic_id)
        legacy_key = (outgoing_chat, None, None)
        if already_mirrored[key] <= 0:
            if key == legacy_key or already_mirrored[legacy_key] <= 0:
                return False
            already_mirrored[legacy_key] -= 1
        self._logger.debug(
            "%s: %s already mirrored to chat#%s, skip", kind_label, link, outgoing_chat
        )
        return True

    @staticmethod
    def _resolve_reply_target(
        config: DirectionConfig,
        reply_to_messages: Dict[Tuple[int, Optional[int]], int],
        outgoing_chat: int,
    ) -> Tuple[Optional[int], Optional[int]]:
        """(reply_to, reply_to_topic_id) for one fan-out target: reply-chain
        to the mirrored parent when its mirror in this target's own topic is
        known, otherwise anchor a new top-level send to the target's own
        topic. Falls back to a pre-migration untagged row — see
        `_with_legacy_topic_fallback`. Shared by new_message and new_album.
        """
        reply_to_msg = EventProcessor._with_legacy_topic_fallback(
            reply_to_messages, outgoing_chat, config.to_topic_id
        )
        outgoing_topic_reply = reply_to_msg is not None and config.to_topic_id is not None
        reply_to = (
            reply_to_msg
            if outgoing_topic_reply or config.to_topic_id is None
            else config.to_topic_id
        )
        reply_to_topic_id = config.to_topic_id if outgoing_topic_reply else None
        return reply_to, reply_to_topic_id

    @staticmethod
    def _unambiguous_mirror_per_channel(
        mirrors: List[MirrorMessage],
    ) -> Dict[Tuple[int, Optional[int]], MirrorMessage]:
        """Group `mirrors` by `(mirror_channel, mirror_topic_id)`, keeping
        only slots reached by a single copy. Rows of one direction (one
        `source_topic_id` too) are one copy in parts (a rich post sent as a
        regular one, `_send_rich_to`): its first part (the least id) stands
        for it. Rows of directions with different source topics collide —
        such a slot is left out entirely rather than guessing. Pre-migration
        rows (no topics recorded, both None) of several topic-scoped
        directions can't be told from one copy's parts: they're taken for
        one too. Shared by `_reply_target_mirrors` and
        `__resolve_tg_link_mirrors`.
        """
        by_key: Dict[Tuple[int, Optional[int]], List[MirrorMessage]] = {}
        for mm in mirrors:
            by_key.setdefault((mm.mirror_channel, mm.mirror_topic_id), []).append(mm)
        return {
            key: min(rows, key=lambda mm: mm.mirror_id)
            for key, rows in by_key.items()
            if len({mm.source_topic_id for mm in rows}) == 1
        }

    @staticmethod
    def _copy_parts(mirror: MirrorMessage, rows: List[MirrorMessage]) -> List[int]:
        """The ids, in order, of the messages `mirror`'s copy is made of, out of
        its post's `rows`: several for a big video sent in parts
        (`RestrictSavingContentBypassFilter`), the first one carrying the text.
        A row from before `source_media_id` is taken for a copy of its own: it
        may be another direction's (see `_unambiguous_mirror_per_channel`)."""
        if mirror.source_media_id is None:
            return [mirror.mirror_id]
        return sorted(
            m.mirror_id for m in rows
            if m.source_media_id is not None
            and (m.mirror_channel, m.mirror_topic_id, m.source_topic_id)
            == (mirror.mirror_channel, mirror.mirror_topic_id, mirror.source_topic_id)
        )

    async def _reply_target_mirrors(
        self: "EventProcessor", chat_id: int, reply_to_msg_id: int
    ) -> Dict[Tuple[int, Optional[int]], int]:
        """Mirror id of ``reply_to_msg_id`` (from ``chat_id``) per
        ``(mirror_channel, mirror_topic_id)`` pair — used to reply-chain a
        mirrored message to its mirrored parent in the same topic.

        A mirror channel can hold more than one mirror of the same source
        message when it's reached by more than one topic-scoped
        ``DirectionConfig``. `_unambiguous_mirror_per_channel` resolves that
        by topic; a slot that's still ambiguous (rows of directions with
        different source topics) is left out entirely rather than
        reply-chaining to a mirror_id that may live in the wrong topic.
        """
        mirrors = await self._database.get_messages(reply_to_msg_id, chat_id)
        return {
            key: mm.mirror_id
            for key, mm in self._unambiguous_mirror_per_channel(mirrors).items()
        }

    async def _refetch_media(
        self: "EventProcessor",
        chat_id: int,
        ids: List[int],
        source_link: str,
        what: str,
        failed: Callable[[str, str], None],
    ) -> Optional[List[types.TypeMessageMedia]]:
        """After a ``FileReferenceExpiredError``: the source messages' fresh
        media (one per id), or None once ``failed(log line, reason)`` said why
        there is none — the refetch failed, or a source post is gone or lost
        its media. ``what``: the log line's start. Flood errors propagate."""
        try:
            fresh_media = await fetch_fresh_media(self._client, chat_id, ids)
        except FLOOD_ERRORS:
            raise
        except Exception as e:
            failed(
                f"{what}. FileReferenceExpiredError: refetch failed. {type(e).__name__}: {e}",
                f"{type(e).__name__}: {e}",
            )
            return None
        if fresh_media is None:
            failed(
                f"{what}. FileReferenceExpiredError: source {source_link} "
                f"is gone, can't refresh file_reference",
                "пост в источнике удалён или остался без медиа",
            )
        return fresh_media

    async def _send_with_reference_refresh(
        self: "EventProcessor",
        *,
        send: Callable[[], Awaitable],
        apply_fresh_media: Callable[[List[types.TypeMessageMedia]], None],
        kind: str,
        outgoing_chat: int,
        chat_id: int,
        ids: List[int],
        source_link: str,
        on_caption_too_long: Optional[Callable[[str], Awaitable[None]]] = None,
        log_kind: Optional[str] = None,
        context_suffix: str = "",
    ):
        """Call `send()`; on ``FileReferenceExpiredError`` refresh the stale
        file_reference by refetching the source message(s) and call `send()`
        again, once, after `apply_fresh_media` has applied the fresh media. Because
        `apply_fresh_media` mutates whatever `send`'s closure reads (the
        outgoing message/album *and* the shared source message/album), the
        same `send` closure serves both attempts unchanged.

        `FloodWaitError`/`FloodPremiumWaitError` propagate from either attempt
        (`_fan_out` persists the rows of the targets already sent before
        they leave it), same contract as every send in this module. A
        ``MediaCaptionTooLongError`` from either attempt is
        dispatched to `on_caption_too_long(context_suffix)` — the caller's
        caption-split fallback, which fully handles the target (tracking
        included) — and the target is then skipped. Without a hook
        (the caption-split fallbacks' own sends, whose caption is already
        empty/safe by construction) it is re-raised from the first attempt.

        Shared by `_send_message_to`'s and `_send_album_to`'s primary sends, and by
        `_send_with_caption_split`'s/`_send_album_with_caption_split`'s own
        retry-after-refresh. Returns `send()`'s result, or `None` if the
        caller should skip (as if via `continue`) this target.
        """
        log_kind = log_kind or kind

        async def _retry_after_refresh():
            try:
                return await send()
            except FLOOD_ERRORS:
                raise
            except Exception as e:
                if isinstance(e, errors.MediaCaptionTooLongError) and on_caption_too_long is not None:
                    await on_caption_too_long(" after file_reference refresh")
                    return None
                self._target_failed(
                    f"Error while sending {log_kind} to chat#{outgoing_chat}{context_suffix} "
                    f"after file_reference refresh. {type(e).__name__}: {e}",
                    f"{type(e).__name__}: {e}",
                )
                return None

        try:
            return await send()
        except FLOOD_ERRORS:
            raise
        except errors.FileReferenceExpiredError:
            # Refetch the source message(s) by id for a fresh file_reference
            # (the one grabbed when the message was iterated went stale
            # before send). `None`: the caller skips (`continue`) this target.
            fresh_media = await self._refetch_media(
                chat_id, ids, f"{kind} {source_link}",
                f"Error while sending {kind} to chat#{outgoing_chat}", self._target_failed,
            )
            if fresh_media is None:
                return None
            apply_fresh_media(fresh_media)
            return await _retry_after_refresh()
        except errors.MediaCaptionTooLongError:
            if on_caption_too_long is None:
                raise
            await on_caption_too_long("")
            return None
        except Exception as e:
            self._target_failed(
                f"Error while sending {log_kind} to chat#{outgoing_chat}{context_suffix}. "
                f"{type(e).__name__}: {e}",
                f"{type(e).__name__}: {e}",
            )
            return None

    async def _send_tail_text(
        self: "EventProcessor",
        *,
        outgoing_chat: int,
        text: str,
        entities: List[types.TypeMessageEntity],
        reply_to_id: Optional[int],
        reply_to_topic_id: Optional[int],
        what: str,
        context_suffix: str,
        link_preview: bool = True,
    ) -> Any:
        """Send one caption-tail text (the part split off a too-long caption)
        with a bounded FloodWait retry, shared by `_send_with_caption_split`'s
        single text and `_send_album_with_caption_split`'s per-caption texts,
        and a rich post's next text sent as a regular post (`_send_rich_to`).
        Returns what was sent (None — lost).
        Waiting out FloodWait in place here (rather than propagating, like every
        other send in this file) is safe only because the media/album it
        replies to is already tracked in the DB by the time this runs. Any
        other failure, or a FloodWait recurring past the retry limit, just
        loses this one tail text — the media stays delivered and tracked.
        """
        attempt = 0
        while True:
            try:
                # NB: a caption's tail isn't written to the DB here — only the
                # media/album is tracked, so a later edit/delete of the source
                # won't touch it (a rich post's texts are: `_send_rich_to`).
                return await send_message(
                    self._client,
                    entity=outgoing_chat,
                    message=text,
                    # `[]`, never `None`: a None would let a client parse_mode
                    # (Telethon defaults to markdown) reformat the raw text.
                    formatting_entities=entities or [],
                    reply_to=reply_to_id,
                    reply_to_topic_id=reply_to_topic_id,
                    link_preview=link_preview,
                )
            except FLOOD_ERRORS as e:
                attempt += 1
                if attempt > _TAIL_SEND_FLOOD_RETRY_LIMIT:
                    self._logger.error(
                        f"Error while sending split {what} tail to chat#{outgoing_chat}"
                        f"{context_suffix}: FloodWait recurring after "
                        f"{_TAIL_SEND_FLOOD_RETRY_LIMIT} retries — giving up, caption "
                        f"text lost ({what} already delivered and tracked)"
                    )
                    return None
                await asyncio.sleep(min(e.seconds, _TAIL_SEND_MAX_SINGLE_WAIT_SEC))
            except Exception as split_err:
                self._logger.error(
                    f"Error while sending split {what} tail to chat#{outgoing_chat}{context_suffix}. "
                    f"{type(split_err).__name__}: {split_err}"
                )
                return None

    async def _send_with_caption_split(
        self: "EventProcessor",
        *,
        outgoing_chat: int,
        chat_id: int,
        message: EventMessage,
        source_link: str,
        filtered_message: EventMessage,
        reply_to: Optional[int],
        reply_to_topic_id: Optional[int],
        config: DirectionConfig,
        track_media: Callable[[Union[types.Message, List[types.Message]]], Awaitable[None]],
        apply_fresh_media: Callable[[List[types.TypeMessageMedia]], None],
        context_suffix: str = "",
    ) -> None:
        """``MediaCaptionTooLongError`` fallback shared by `_send_message_to`'s primary
        send attempt and its file_reference-refresh retry: send the media without
        a caption, then the caption as a separate reply.

        A ``FileReferenceExpiredError`` from this fallback's own send (the
        reference was already stale on the primary, not-yet-refreshed attempt)
        gets the same one-refresh-then-retry treatment as the primary send,
        via `_send_with_reference_refresh`.
        """
        if not filtered_message.media or not filtered_message.message:
            self._target_failed(
                f"Error while sending message to chat#{outgoing_chat}{context_suffix}. "
                f"MediaCaptionTooLongError",
                "MediaCaptionTooLongError",
            )
            return
        # Caption > 1024 chars: send media without caption, then text separately
        text, entities = filtered_message.message, filtered_message.entities
        filtered_message.message = ""
        filtered_message.entities = None

        outgoing_message = await self._send_with_reference_refresh(
            send=lambda: send_message(
                self._client,
                entity=outgoing_chat,
                message=filtered_message,
                formatting_entities=None,
                reply_to=reply_to,
                reply_to_topic_id=reply_to_topic_id,
                invert_media=filtered_message.invert_media,
                message_effect_id=filtered_message.effect,
            ),
            apply_fresh_media=apply_fresh_media,
            kind="message",
            outgoing_chat=outgoing_chat,
            chat_id=chat_id,
            ids=[message.id],
            source_link=source_link,
            log_kind="split message",
            context_suffix=context_suffix,
        )
        if outgoing_message is None:
            return
        # Track the media now, before the tail-text send below: that send may
        # need to wait out a long FloodWait, and the media above is already
        # delivered — it must not depend on the tail's outcome to be recorded,
        # or a crash during the wait would make past_mode resend it.
        await track_media(outgoing_message)
        sent = outgoing_message if isinstance(outgoing_message, list) else [outgoing_message]
        first_id = next((m.id for m in sent if m is not None), None)
        for part, part_entities in text_parts(text, entities):  # a footer can take it over the limit
            await self._send_tail_text(
                outgoing_chat=outgoing_chat,
                text=part,
                entities=part_entities,
                reply_to_id=first_id,
                reply_to_topic_id=config.to_topic_id,
                what="message",
                context_suffix=context_suffix,
            )

    async def _send_album_with_caption_split(
        self: "EventProcessor",
        *,
        outgoing_chat: int,
        chat_id: int,
        idxs: List[int],
        album_link: str,
        files: List[types.TypeMessageMedia],
        captions: List[str],
        album_entities: List[List[types.TypeMessageEntity]],
        reply_to: Optional[int],
        reply_to_topic_id: Optional[int],
        config: DirectionConfig,
        track_media: Callable[[List[types.Message]], Awaitable[None]],
        apply_fresh_media: Callable[[List[types.TypeMessageMedia]], None],
        invert_media: Optional[bool],
        message_effect_id: Optional[int],
        context_suffix: str = "",
    ) -> None:
        """``MediaCaptionTooLongError`` fallback shared by `_send_album_to`'s primary
        send attempt and its file_reference-refresh retry: strip captions over
        1024 chars into separate text messages replying to the album, then send
        it with the safe captions.

        A ``FileReferenceExpiredError`` from this fallback's own send (the
        reference was already stale on the primary, not-yet-refreshed attempt)
        gets the same one-refresh-then-retry treatment as the primary send,
        via `_send_with_reference_refresh`.
        """
        texts_to_send = []
        safe_captions = []
        safe_entities: List[List[types.TypeMessageEntity]] = []
        for i, caption in enumerate(captions):
            if caption_too_long(caption):
                texts_to_send.append((i, caption, album_entities[i]))
                safe_captions.append("")
                safe_entities.append([])
            else:
                safe_captions.append(caption)
                safe_entities.append(album_entities[i])

        outgoing_messages = await self._send_with_reference_refresh(
            send=lambda: send_file(
                self._client,
                entity=outgoing_chat,
                caption=safe_captions,
                file=files,
                formatting_entities=safe_entities,
                reply_to=reply_to,
                reply_to_topic_id=reply_to_topic_id,
                invert_media=invert_media,
                message_effect_id=message_effect_id,
            ),
            apply_fresh_media=apply_fresh_media,
            kind="album",
            outgoing_chat=outgoing_chat,
            chat_id=chat_id,
            ids=idxs,
            source_link=album_link,
            log_kind="split album",
            context_suffix=context_suffix,
        )
        if outgoing_messages is None:
            return
        # Track the album now, before the tail-caption sends below: those may
        # need to wait out a long FloodWait, and the album above is already
        # delivered — it must not depend on the tail's outcome to be recorded,
        # or a crash during the wait would make past_mode resend it.
        await track_media(outgoing_messages)
        for i, text, entities in texts_to_send:
            if i >= len(outgoing_messages):
                # Same "count mismatch, can't trust the mapping" case
                # track_media already guards for the DB insert — here it
                # means there's no sent message to anchor this tail text to.
                self._logger.error(
                    f"Error while sending split album tail to chat#{outgoing_chat}"
                    f"{context_suffix}: album send returned fewer messages than "
                    f"sent, can't anchor caption for source item {i}"
                )
                continue
            for part, part_entities in text_parts(text, entities):  # a footer can take it over the limit
                await self._send_tail_text(
                    outgoing_chat=outgoing_chat,
                    text=part,
                    entities=part_entities,
                    reply_to_id=outgoing_messages[i].id,
                    reply_to_topic_id=config.to_topic_id,
                    what="album",
                    context_suffix=context_suffix,
                )

    async def new_message(
        self: "EventProcessor", chat_id: int, message: EventMessage, message_link: str
    ):
        fp = self._fingerprint(chat_id, [message])
        await self._after_fanouts(chat_id, [message.id])
        async with self._track_fanout([(chat_id, message.id)]), \
                self._recording(chat_id, [message.id], message_link), \
                self._dedup_turn(fp):
            await self._fan_out(chat_id, [message], message_link, fp, album=False)

    async def new_album(
        self: "EventProcessor", chat_id: int, album: EventAlbumMessage, album_link: str
    ) -> None:
        fp = self._fingerprint(chat_id, album)
        await self._after_fanouts(chat_id, [m.id for m in album])
        async with self._track_fanout([(chat_id, m.id) for m in album]), \
                self._recording(chat_id, [m.id for m in album], album_link), \
                self._dedup_turn(fp):
            await self._fan_out(chat_id, album, album_link, fp, album=True)

    @__handle_exceptions
    async def _fan_out(
        self: "EventProcessor", chat_id: int, source: List[EventMessage], link: str,
        fp: Optional[str], *, album: bool,
    ) -> None:
        """`new_message`'s and `new_album`'s fan-out: `source` (the message as a
        one-item list, or the album) to every target of `chat_id` — the skips,
        the link rewrite and the filters per target, then `_send_message_to` /
        `_send_album_to`."""
        strict_media_mode.set(self._strict_media_errors)
        label = "[New album]" if album else "[New message]"
        first = source[0]
        if not album and first.action is not None:
            self._logger.info(f"{label}: {link} is a service message, skipping")
            return

        restricted_saving_content: bool = bool(first.chat and first.chat.noforwards)

        outgoing_chats = self._chat_mapping.get(chat_id)
        if not outgoing_chats:
            self._logger.warning(
                f"{label}: No target chats for chat#{chat_id}" if album
                else f"{label}: No target chats for message {link}"
            )
            return

        # Past the skips above (a service message isn't «cut off»); one a direction
        # skips later (its topic, its filters) still is — they may need the closed client.
        self._stopped()
        self._logger.info(f"{label}: {link}")

        answered = _answered_id(first, chat_id)
        if answered is not None and any(
            c.comments_of is not None for configs in outgoing_chats.values() for c in configs
        ):
            # The comment it answers may still be on its way (it waits for its post).
            await self._await_fanouts(chat_id, [answered])
        reply_to_messages: Dict[Tuple[int, Optional[int]], int] = (
            await self._reply_target_mirrors(chat_id, answered) if answered is not None else {}
        )

        # Copy quiz poll as simple poll
        if isinstance(first.media, types.MessageMediaPoll):
            first.media.poll.quiz = None

        ids = [m.id for m in source]
        inserted: List[MirrorMessage] = []
        # Resolve each distinct t.me link once for the whole fan-out.
        link_cache: dict = {}
        # Targets that already hold a mirror of this source in a given topic —
        # skip them so a past_mode retry (or a re-delivered update) can't send
        # a duplicate.
        already_mirrored = Counter(
            (m.mirror_channel, m.source_topic_id, m.mirror_topic_id)
            for m in await self._database.get_messages(first.id, chat_id)
        )

        async def flush_inserted() -> None:
            """Persists the buffered rows, leaving them queued for a later
            flush if the write fails — the targets they describe are already
            sent, so losing their rows would strand them for a later
            edit/delete/resync."""
            if not inserted:
                return
            try:
                await self._database.insert_batch(inserted)
            except Exception as e:
                self._logger.error(
                    f"{len(inserted)} message(s) sent but NOT tracked in DB "
                    f"({link}): {type(e).__name__}: {e}"
                )
            else:
                # Written — drop them so a later flush in this same fan-out
                # doesn't re-insert them (duplicate binding_id rows).
                inserted.clear()

        outcomes = current_outcomes.get() or Outcomes()
        delivered = False  # the current target's
        left_out: List[int] = []  # the same

        async def record(
            outgoing_chat: int, config: DirectionConfig, rows: Optional[List[MirrorMessage]]
        ) -> None:
            """A target delivered: its rows (None — delivered, but they can't
            be told apart) persisted before the send delay, so a kill during
            the sleep can't leave a delivered post untracked."""
            nonlocal delivered
            delivered = True
            outcomes.sent()
            if rows is None:
                return
            inserted.extend(
                r._replace(source_media_id=WITHOUT_FILE) if r.original_id in outcomes.noted else r for r in rows
            )
            if rows:
                # An album's items left out (a file too big): found by its replies, comments, links.
                inserted.extend(rows[0]._replace(original_id=i, source_media_id=LEFT_OUT) for i in left_out)
            await flush_inserted()
            await self._remember_sent(fp, outgoing_chat, config, chat_id, ids)

        try:
            for outgoing_chat, configs in outgoing_chats.items():
                for config in [c for c in configs if self._matches_from_topic(c, first)]:
                    if config.comments_of is not None and discussion_post_id(first, config.comments_of) is not None:
                        continue  # the channel's post: Telegram puts our copy's into our group
                    if self._already_mirrored_skip(
                        label, link, outgoing_chat, config, already_mirrored
                    ):
                        continue
                    if self._restricted_content_blocks(
                        config, restricted_saving_content, chat_id, outgoing_chat
                    ):
                        continue
                    outcomes.expect(outgoing_chat, config.to_topic_id)
                    if await self._is_repeat(fp, outgoing_chat, config, chat_id, ids):
                        outcomes.duplicate()
                        self._logger.info(
                            f"{label}: {link} is a repeat in chat#{outgoing_chat}, skipping"
                        )
                        continue

                    copies = self.copy_album(source) if album else [self.copy_message(first)]
                    # Rewrite internal t.me links BEFORE filters can strip them (copy mode only)
                    if config.mode == "copy":
                        for msg in copies:
                            await self._rewrite_links(
                                msg, chat_id, outgoing_chat,
                                config.fallback_link_url, link_cache, config.to_topic_id,
                            )

                    try:
                        filter_action, filtered = await self._filter(
                            config, copies if album else copies[0],
                            events.Album.Event if album else events.NewMessage.Event,
                            outgoing_chat,
                        )
                    except (*FLOOD_ERRORS, MediaDownloadError):
                        raise  # past the per-target handler below: see the outer one
                    except Exception as e:
                        # A bug in one target's filter chain must not abort delivery
                        # to the remaining targets in this fan-out.
                        self._target_failed(
                            f"{label}: filter chain failed for chat#{outgoing_chat}, "
                            f"skipping this target. {type(e).__name__}: {e}",
                            f"сбой фильтра: {type(e).__name__}: {e}",
                            exc_info=True,
                        )
                        continue

                    if filter_action is FilterAction.DISCARD:
                        outcomes.filtered()
                        self._logger.info(
                            f"{label}: Message {link} was skipped "
                            f"by the filter for chat#{outgoing_chat}"
                        )
                        continue

                    reply_to, reply_to_topic_id = self._resolve_reply_target(
                        config, reply_to_messages, outgoing_chat
                    )
                    if config.comments_of is not None and reply_to is None and first.is_reply:
                        # The comment it answers isn't copied, or it's the post itself.
                        try:
                            reply_to, goes = await self._comment_reply_to(
                                chat_id, first, outgoing_chat, config.comments_of
                            )
                        except (*FLOOD_ERRORS, PostNotCopiedYet):
                            raise
                        except Exception as e:
                            if self._strict_media_errors:  # a replay: tried again, as a download
                                raise MediaDownloadError(
                                    f"{link}: its post not found ({type(e).__name__}: {e})", message_id=first.id,
                                ) from e
                            self._target_failed(
                                f"{label}: {link}: its post not found for chat#{outgoing_chat}. "
                                f"{type(e).__name__}: {e}",
                                f"{type(e).__name__}: {e}",
                            )
                            continue
                        if not goes:
                            outcomes.filtered()
                            self._logger.info(
                                f"{label}: {link} comments a post with no copy, skipped for chat#{outgoing_chat}"
                            )
                            continue
                    send_to, sent_source = self._send_album_to if album else self._send_message_to, source
                    left_out = sorted({*ids} - {m.id for m in filtered}) if album else []
                    if album and len(filtered) == 1 and (left_out or filtered[0].media is None):  # files too big
                        send_to, filtered = self._send_message_to, filtered[0]
                        sent_source = [m for m in source if m.id == filtered.id]
                    if self._before_send is not None:
                        await self._before_send()
                    delivered = False
                    await send_to(
                        chat_id=chat_id,
                        source=sent_source,
                        link=link,
                        outgoing_chat=outgoing_chat,
                        config=config,
                        filtered=filtered,
                        reply_to=reply_to,
                        reply_to_topic_id=reply_to_topic_id,
                        record=functools.partial(record, outgoing_chat, config),
                    )
                    if delivered and config.send_delay:
                        await asyncio.sleep(config.send_delay)
        except (*FLOOD_ERRORS, MediaDownloadError):
            # Earlier fan-out targets are already sent — persist their rows
            # before this propagates (to past_mode's retry wrapper).
            await flush_inserted()
            raise

        await flush_inserted()

    async def _send_message_to(
        self: "EventProcessor",
        *,
        chat_id: int,
        source: List[EventMessage],
        link: str,
        outgoing_chat: int,
        config: DirectionConfig,
        filtered: EventMessage,
        reply_to: Optional[int],
        reply_to_topic_id: Optional[int],
        record: Callable[[Optional[List[MirrorMessage]]], Awaitable[None]],
    ) -> None:
        """One target of `_fan_out` for a single message: send (or forward)
        `filtered`, track it (`record`; `_fan_out` waits `config.send_delay`)."""
        if config.mode == "copy" and filtered.rich_message is not None:
            await self._send_rich_to(
                chat_id=chat_id, link=link, outgoing_chat=outgoing_chat, config=config,
                filtered=filtered, reply_to=reply_to, reply_to_topic_id=reply_to_topic_id, record=record,
                source_media=media_key(source[0]),
            )
            return
        message = source[0]
        tail = []  # a text over Telegram's limit (a footer made it longer): its next parts
        if config.mode == "copy" and isinstance(filtered.media, (type(None), types.MessageMediaWebPage)):
            (filtered.message, filtered.entities), *tail = text_parts(filtered.message, filtered.entities)

        async def track_media(sent: Union[types.Message, List[types.Message]]) -> None:
            await record([
                MirrorMessage(
                    original_id=filtered.id,
                    original_channel=chat_id,
                    mirror_id=m.id,
                    mirror_channel=outgoing_chat,
                    mirror_topic_id=config.to_topic_id,
                    source_topic_id=config.from_topic_id,
                    source_media_id=source_media_id(message.media),
                )
                # several: a big video's parts (`RestrictSavingContentBypassFilter`)
                for m in (sent if isinstance(sent, list) else [sent])
                if m is not None  # Telegram didn't say which message a part became
            ])

        def apply_fresh_media(fresh: List[types.TypeMessageMedia]) -> None:
            if not isinstance(filtered.media, list):  # a big video's parts: uploads, see _keep_filter_uploads
                filtered.media = fresh[0]
            # Also refresh the shared source message: every remaining fan-out
            # target for it copies from `message`, and would otherwise redo
            # this same refetch against the same stale reference once per
            # target.
            message.media = fresh[0]

        async def do_send():
            if config.mode == "copy":
                return await send_message(
                    self._client,
                    entity=outgoing_chat,
                    message=filtered,
                    formatting_entities=filtered.entities,
                    reply_to=reply_to,
                    reply_to_topic_id=reply_to_topic_id,
                    invert_media=filtered.invert_media,
                    message_effect_id=filtered.effect,
                )
            return await forward_messages(
                self._client,
                entity=outgoing_chat,
                messages=message,
                reply_to_topic_id=config.to_topic_id,
            )

        async def on_caption_too_long(context_suffix: str) -> None:
            # Tracking (if the media was actually delivered) happens inside
            # _send_with_caption_split.
            await self._send_with_caption_split(
                outgoing_chat=outgoing_chat,
                chat_id=chat_id,
                message=message,
                source_link=link,
                filtered_message=filtered,
                reply_to=reply_to,
                reply_to_topic_id=reply_to_topic_id,
                config=config,
                track_media=track_media,
                apply_fresh_media=apply_fresh_media,
                context_suffix=context_suffix,
            )

        # The media's file_reference (grabbed when the message was iterated)
        # can go stale before we get to send it — refetch the source message
        # for a fresh one and retry once (FileReferenceExpiredError, copy mode
        # only).
        sent = await self._send_with_reference_refresh(
            send=do_send,
            apply_fresh_media=apply_fresh_media,
            kind="message",
            outgoing_chat=outgoing_chat,
            chat_id=chat_id,
            ids=[message.id],
            source_link=link,
            on_caption_too_long=on_caption_too_long,
        )
        if sent is None:
            return
        await track_media(sent)
        # Not tracked, as a caption's tail (`_send_with_caption_split`): an edit
        # reaches the first part. In the target's topic, as a new post (`_send_rich_to`'s rest);
        # a comment's — under the same post.
        rest_reply_to, rest_reply_to_topic_id = self._resolve_reply_target(config, {}, outgoing_chat)
        if config.comments_of is not None:
            rest_reply_to = reply_to
        for text, entities in tail:
            await self._send_tail_text(
                outgoing_chat=outgoing_chat, text=text, entities=entities,
                reply_to_id=rest_reply_to, reply_to_topic_id=rest_reply_to_topic_id,
                what="message", context_suffix="", link_preview=False,
            )

    async def _send_rich_to(
        self: "EventProcessor",
        *,
        chat_id: int,
        link: str,
        outgoing_chat: int,
        config: DirectionConfig,
        filtered: EventMessage,
        reply_to: Optional[int],
        reply_to_topic_id: Optional[int],
        record: Callable[[Optional[List[MirrorMessage]]], Awaitable[None]],
        source_media: Optional[int],
    ) -> None:
        """`_send_message_to` for a rich post (``telemirror.richmessage``): sent
        as one when the account may (Telegram Premium), else as a regular post —
        its photos in albums, then its text in messages (the album's caption
        when it fits). Every message sent is tracked as the post's: its photos
        and files (all or none: else the target fails) by `record` before its
        texts are sent (as `_send_with_caption_split` does), the texts after."""
        rest: list = []  # (text, entities, None) of a regular post's next parts
        # Only the first part is the reply (if the post is one): the rest are
        # in the target's topic, as a new post; a comment's — under the same post.
        rest_reply_to, rest_reply_to_topic_id = self._resolve_reply_target(config, {}, outgoing_chat)
        if config.comments_of is not None:
            rest_reply_to = reply_to

        def rows(sent: list) -> List[MirrorMessage]:
            return [
                MirrorMessage(
                    original_id=filtered.id,
                    original_channel=chat_id,
                    mirror_id=m.id,
                    mirror_channel=outgoing_chat,
                    mirror_topic_id=config.to_topic_id,
                    source_topic_id=config.from_topic_id,
                    source_media_id=source_media,  # `media_key`: an edit keeps the copy's while it's the same
                )
                for m in sent if m is not None
            ]

        async def send_first() -> list:
            if not self._rich_unsupported:
                try:
                    return [await send_message(
                        self._client, entity=outgoing_chat, message=filtered,
                        reply_to=reply_to, reply_to_topic_id=reply_to_topic_id,
                    )]
                except errors.BadRequestError as e:
                    if not e.message.startswith("RICH_MESSAGE_"):
                        raise
                    if e.message == "RICH_MESSAGE_UNSUPPORTED":
                        self._rich_unsupported = True
                        self._logger.info(
                            f"[New message]: {link} is a rich post, sent to chat#{outgoing_chat} "
                            f"as a regular one (no Telegram Premium); so are the next ones till a restart"
                        )
                    else:  # this post alone: the next rich ones are tried as rich
                        self._logger.warning(
                            f"[New message]: {link} is a rich post Telegram refused ({e.message}), "
                            f"sent to chat#{outgoing_chat} as a regular one"
                        )
            chunks, albums = flat_parts(filtered)
            parts: list = [("", [], album) for album in albums]
            if (parts and len(chunks) == 1 and not caption_too_long(chunks[0][0])
                    and takes_caption(albums[0][0])):  # a sticker, a round video: the text apart
                parts[0] = (*chunks.pop(), albums[0])
            parts += [(text, entities, None) for text, entities in chunks]
            if not parts:
                raise ValueError("the rich post has neither text nor media")
            # Its photos and files all or none: one part not sent (the mirror
            # stopping too), those sent go (the target fails, a retry sends the
            # post anew). A FloodWait past the first waited out in place, as a
            # caption's tail's (`_send_tail_text`): a retry would hit it again
            # at the same album. Its texts after them, as such a tail.
            first = max(1, sum(1 for _, _, files in parts if files))
            rest[:] = parts[first:]
            sent: list = []
            try:
                for i, (text, entities, files) in enumerate(parts[:first]):
                    for attempt in range(_TAIL_SEND_FLOOD_RETRY_LIMIT + 1):
                        try:
                            part = await send_message(
                                self._client, entity=outgoing_chat, message=text, formatting_entities=entities,
                                file=files[0] if files and len(files) == 1 else files,
                                reply_to=reply_to if i == 0 else rest_reply_to,
                                reply_to_topic_id=reply_to_topic_id if i == 0 else rest_reply_to_topic_id,
                                link_preview=False,  # a rich post has none
                            )
                            break
                        except FLOOD_ERRORS as e:
                            # one longer than the waits left: not waited for in vain
                            left = (_TAIL_SEND_FLOOD_RETRY_LIMIT - attempt) * _TAIL_SEND_MAX_SINGLE_WAIT_SEC
                            if i == 0 or attempt == _TAIL_SEND_FLOOD_RETRY_LIMIT or e.seconds > left:
                                raise
                            await asyncio.sleep(min(e.seconds, _TAIL_SEND_MAX_SINGLE_WAIT_SEC))
                    sent += [m for m in (part if isinstance(part, list) else [part]) if m is not None]
            except BaseException as error:
                if sent:
                    try:
                        await self._client.delete_messages(outgoing_chat, [m.id for m in sent])
                    except Exception as e:
                        # The mirror stops (its client off: Telethon cancels the send) —
                        # tracked as the post's copy, so a retry doesn't send them again.
                        # Else left untracked: a retry sends the post whole, not its rest.
                        stopping = isinstance(error, asyncio.CancelledError)
                        self._logger.error(
                            f"{len(sent)} message(s) of {link} left in chat#{outgoing_chat} unfinished: "
                            f"not deleted{', kept as its copy' if stopping else ''}. {type(e).__name__}: {e}"
                        )
                        if stopping:
                            try:
                                # shielded: Telethon cancels the task again as it stops
                                await asyncio.shield(self._database.insert_batch(rows(sent)))
                            except Exception as e:  # noqa: BLE001 - the error raised below is the one to tell
                                self._logger.error(
                                    f"{len(sent)} message(s) of {link} left in chat#{outgoing_chat} untracked. "
                                    f"{type(e).__name__}: {e}"
                                )
                raise
            return sent

        # A stale file_reference of its photos isn't refreshed: the refetch
        # finds no `media` and fails the target (a retry fetches it anew).
        first = await self._send_with_reference_refresh(
            send=send_first,
            apply_fresh_media=lambda _fresh: None,
            kind="message",
            outgoing_chat=outgoing_chat,
            chat_id=chat_id,
            ids=[filtered.id],
            source_link=link,
        )
        if first is None:
            return
        await record(rows(first))
        sent_rest: list = []
        for text, entities, _ in rest:
            part = await self._send_tail_text(
                outgoing_chat=outgoing_chat, text=text, entities=entities,
                reply_to_id=rest_reply_to, reply_to_topic_id=rest_reply_to_topic_id,
                what="rich post", context_suffix="", link_preview=False,
            )
            if part is not None:
                sent_rest.append(part)
        if sent_rest:
            try:
                await self._database.insert_batch(rows(sent_rest))
            except Exception as e:
                self._logger.error(
                    f"{len(sent_rest)} message(s) of {link} sent but NOT tracked in DB: "
                    f"{type(e).__name__}: {e}"
                )

    async def _send_album_to(
        self: "EventProcessor",
        *,
        chat_id: int,
        source: List[EventMessage],
        link: str,
        outgoing_chat: int,
        config: DirectionConfig,
        filtered: EventAlbumMessage,
        reply_to: Optional[int],
        reply_to_topic_id: Optional[int],
        record: Callable[[Optional[List[MirrorMessage]]], Awaitable[None]],
    ) -> None:
        """One target of `_fan_out` for an album: send (or forward)
        `filtered`, track it (`record`; `_fan_out` waits `config.send_delay`)."""
        album = source
        idxs = [m.id for m in filtered]
        files: List[types.TypeMessageMedia] = [m.media for m in filtered]
        # Use raw message text with explicit formatting_entities to avoid
        # double-parsing (workaround for github.com/LonamiWebs/Telethon/issues/3065)
        captions = [m.message or "" for m in filtered]
        album_entities: List[List[types.TypeMessageEntity]] = [m.entities or [] for m in filtered]
        invert_media = filtered[0].invert_media
        message_effect_id = filtered[0].effect

        async def track_media(sent: List[types.Message]) -> None:
            if len(sent) != len(idxs):
                await record(None)
                # The positional zip below maps each sent message back to a
                # source id; a count mismatch means we can't trust that
                # mapping. Skip tracking rather than write wrong rows — the
                # album is delivered, it just won't be reachable by a later
                # edit/delete of the source.
                self._logger.error(
                    f"[New album]: send to chat#{outgoing_chat} returned "
                    f"{len(sent)} message(s) for {len(idxs)} "
                    f"source item(s) — album NOT tracked (edit/delete of "
                    f"the source won't reach it)"
                )
                return
            if None in sent:
                # A forward of an album whose items were partly deleted at the
                # source meanwhile: `None` in their places, the rest still in order.
                self._logger.warning(
                    f"[New album]: send to chat#{outgoing_chat} delivered "
                    f"{len(sent) - sent.count(None)} of {len(idxs)} item(s) — "
                    f"the rest are gone at the source"
                )
            source_media_by_id = {m.id: m.media for m in album}
            await record([
                MirrorMessage(
                    original_id=idxs[message_index],
                    original_channel=chat_id,
                    mirror_id=sent_message.id,
                    mirror_channel=outgoing_chat,
                    mirror_topic_id=config.to_topic_id,
                    source_topic_id=config.from_topic_id,
                    source_media_id=source_media_id(source_media_by_id.get(idxs[message_index])),
                )
                for message_index, sent_message in enumerate(sent)
                if sent_message is not None
            ])

        def apply_fresh_media(fresh: List[types.TypeMessageMedia]) -> None:
            # In place, so the retry sends it. Also refresh the shared source
            # album: every remaining fan-out target for it copies from
            # `album`, and would otherwise redo this same refetch against the
            # same stale references once per target.
            files[:] = _keep_filter_uploads(files, fresh)
            fresh_media_by_id = dict(zip(idxs, fresh, strict=True))
            for original_message in album:
                if original_message.id in fresh_media_by_id:
                    original_message.media = fresh_media_by_id[original_message.id]

        async def do_send():
            if config.mode == "copy":
                return await send_file(
                    self._client,
                    entity=outgoing_chat,
                    caption=captions,
                    file=files,
                    formatting_entities=album_entities,
                    reply_to=reply_to,
                    reply_to_topic_id=reply_to_topic_id,
                    invert_media=invert_media,
                    message_effect_id=message_effect_id,
                )
            return await forward_messages(
                self._client,
                entity=outgoing_chat,
                messages=album,
                reply_to_topic_id=config.to_topic_id,
            )

        async def on_caption_too_long(context_suffix: str) -> None:
            # Tracking (if the album was actually delivered) happens inside
            # _send_album_with_caption_split.
            await self._send_album_with_caption_split(
                outgoing_chat=outgoing_chat,
                chat_id=chat_id,
                idxs=idxs,
                album_link=link,
                files=files,
                captions=captions,
                album_entities=album_entities,
                reply_to=reply_to,
                reply_to_topic_id=reply_to_topic_id,
                config=config,
                track_media=track_media,
                apply_fresh_media=apply_fresh_media,
                invert_media=invert_media,
                message_effect_id=message_effect_id,
                context_suffix=context_suffix,
            )

        # See _send_message_to: one of the album's file_references can go
        # stale before send — refetch the source messages and retry once
        # (FileReferenceExpiredError, copy mode only).
        sent = await self._send_with_reference_refresh(
            send=do_send,
            apply_fresh_media=apply_fresh_media,
            kind="album",
            outgoing_chat=outgoing_chat,
            chat_id=chat_id,
            ids=idxs,
            source_link=link,
            on_caption_too_long=on_caption_too_long,
        )
        if sent is not None:
            await track_media(sent)

    def _own(self: "EventProcessor", chat_id: int, rows: list) -> list:
        """The copies on this mirror's directions from ``chat_id``: another
        project's on the account (``telemirror.live``) or a direction taken off
        the config aren't this one's to edit or delete."""
        targets = self._chat_mapping.get(chat_id, {})
        return [row for row in rows if row.mirror_channel in targets]

    @__handle_exceptions
    async def edit_message(
        self: "EventProcessor", chat_id: int, message: EventMessage, message_link: str
    ):
        # Same race as delete_message: a source message edited almost
        # immediately after posting can race a still in-progress
        # new_message/new_album fan-out for it — wait for that fan-out to
        # finish before reading the DB, so every target it actually reached
        # gets the edit, not just the ones tracked so far.
        await self._await_fanouts(chat_id, [message.id])
        # Its own copies only, before the album check: another project's on
        # the account (``_own``) may be in while this one's album isn't yet.
        outgoing_messages = self._own(chat_id, await self._database.get_messages(message.id, chat_id))
        if (
            not outgoing_messages
            and message.grouped_id
            and message.date is not None
            and time.time() - message.date.timestamp() < _ALBUM_EDIT_RACE_WINDOW_SEC
        ):
            # The album event may not be dispatched yet: see _ALBUM_EVENT_DELAY_SEC.
            await asyncio.sleep(_ALBUM_EVENT_GRACE_SEC)
            await self._await_fanouts(chat_id, [message.id])
            outgoing_messages = self._own(chat_id, await self._database.get_messages(message.id, chat_id))
        if not outgoing_messages:
            self._logger.warning(
                f"[Edit message]: No target messages to edit for {message_link}"
            )
            return

        self._logger.info(f"[Edit message]: {message_link}")

        # Resolve each distinct t.me link once for every mirror of this edit.
        link_cache: dict = {}
        # a rich post's: its `media_key` (its photos are in its blocks, not `media`)
        current_media_id = media_key(message) if message.rich_message is not None else source_media_id(message.media)
        # Prevent `MediaPrevInvalidError`: The old media cannot be edited
        # with anything else (such as stickers or voice notes). Judged on the
        # source: a re-uploading filter (RestrictSavingContentBypassFilter)
        # turns the media into an `InputMediaUploadedDocument`, but never
        # changes its kind, and the mirror's old media is of the same kind.
        edit_media_allowed = (
            not isinstance(message.media, types.MessageMediaDocument)
            or not isinstance(message.media.document, types.Document)
            or not any(
                (isinstance(attr, types.DocumentAttributeAudio) and attr.voice is True)
                or isinstance(attr, types.DocumentAttributeSticker)
                for attr in message.media.document.attributes
            )
        )

        if (
            not message.message
            and isinstance(message.media, types.MessageMediaDocument)
            and not takes_caption(message.media)
        ):
            # A sticker, a round video without text: its media not replaced — nothing to edit
            # (and the copy's media dropped below, FooterFilter would give it a caption).
            self._logger.info(f"[Edit message]: {message_link} is a sticker or a round video — nothing to edit")
            return

        def copy_key(m: MirrorMessage) -> Tuple[int, Optional[int], Optional[int]]:
            return m.mirror_channel, m.mirror_topic_id, m.source_topic_id  # one direction's copy

        # handled whole: their other messages are skipped
        done_copies: Set[Tuple[int, Optional[int], Optional[int]]] = set()
        without_file = {copy_key(m) for m in outgoing_messages if m.source_media_id in (LEFT_OUT, WITHOUT_FILE)}
        for outgoing_message in outgoing_messages:
            if copy_key(outgoing_message) in done_copies:
                continue  # another part of a copy already edited
            parts_ids = (
                self._copy_parts(outgoing_message, outgoing_messages) if message.rich_message is None
                else [outgoing_message.mirror_id]
            )
            if outgoing_message.mirror_id != parts_ids[0]:
                continue  # a big video's next part: the text is the first one's
            configs = self._chat_mapping[chat_id][outgoing_message.mirror_channel]
            if any(c.comments_of is not None and discussion_post_id(message, c.comments_of) is not None
                   for c in configs):
                continue  # the channel's post in its discussion group: Telegram edits ours itself
            configs_to_try = self._configs_to_try_for_topic(
                configs,
                outgoing_message.source_topic_id,
                outgoing_message.mirror_topic_id,
                lambda c: c.disable_edit,
            )
            editing = next((c for c in configs_to_try if c.disable_edit is not True and c.mode != "forward"), None)
            if editing is not None and copy_key(outgoing_message) in without_file:
                done_copies.add(copy_key(outgoing_message))  # told once, not for each of its messages
                self._logger.warning(
                    f"{message_link} изменён в источнике, а наша копия "
                    f"{private_message_link(outgoing_message.mirror_channel, outgoing_message.mirror_id)} — "
                    "без файла больше 2 ГБ: правка в неё не внесена. Внесите её вручную, если нужна."
                )
                continue
            rich_copy = None
            if message.rich_message is not None and editing is not None:
                try:
                    rich_copy = await self._rich_copy(outgoing_message)
                except Exception as e:
                    # As an edit's own error below: this copy only, not the rest.
                    self._logger.error(
                        f"Error while reading the copy {outgoing_message.mirror_channel}#"
                        f"{outgoing_message.mirror_id} of {message_link}. {type(e).__name__}: {e}"
                    )
                    continue
                if rich_copy is None:
                    # Sent as a regular post (no Telegram Premium then): its texts.
                    done_copies.add(copy_key(outgoing_message))
                    parts = [m for m in outgoing_messages if copy_key(m) == copy_key(outgoing_message)]
                    try:
                        await self._edit_regular_copy(chat_id, message, message_link, parts, editing, link_cache)
                    except Exception as e:
                        self._logger.error(
                            f"Error while editing the copy {outgoing_message.mirror_channel}#"
                            f"{outgoing_message.mirror_id} of {message_link}. {type(e).__name__}: {e}"
                        )
                    continue

            # A rich copy's photos, as filtered at the send, while the post's are the same
            # (as a regular copy's media below): not downloaded, stamped and uploaded again.
            kept_media = None
            if (
                rich_copy is not None
                and outgoing_message.source_media_id is not None
                and outgoing_message.source_media_id == current_media_id
            ):
                kept_media = [*rich_copy.rich_message.photos, *rich_copy.rich_message.documents]

            for config in configs_to_try:
                if config.disable_edit is True or config.mode == "forward":
                    continue

                message_copy = self.copy_message(message)
                if not edit_media_allowed or len(parts_ids) > 1 or (
                    outgoing_message.source_media_id is not None
                    and outgoing_message.source_media_id == current_media_id
                ):
                    # The mirror's media won't be replaced: a voice
                    # note/sticker can't be, nor one part of a big video by
                    # another whole video, and on a caption-only edit the
                    # mirror already carries this media (processed when it
                    # was sent). Without media every re-uploading filter is a
                    # no-op, so nothing is downloaded, re-stamped or
                    # re-encoded, and the mirror's media is left as it is.
                    message_copy.media = None

                try:
                    # Same order as new_message: rewrite internal t.me links
                    # before the filters (copy mode only — forward is skipped
                    # above), or the edit would revert them to the source's.
                    await self._rewrite_links(
                        message_copy, chat_id, outgoing_message.mirror_channel,
                        config.fallback_link_url, link_cache, config.to_topic_id,
                    )
                    filter_action, filtered_message = await self._filter(
                        config, message_copy, events.MessageEdited.Event,
                        outgoing_message.mirror_channel, kept_media,
                    )
                except FLOOD_ERRORS as e:
                    # Same give-up-on-this-message reasoning as the _do_edit()
                    # flood handler below: the flood is account-wide, so a
                    # sibling config's filter chain would just hit it again.
                    self._logger.warning(
                        f"FloodWait while filtering edited message for "
                        f"{outgoing_message.mirror_channel}#{outgoing_message.mirror_id}. "
                        f"{type(e).__name__}: {e}"
                    )
                    break
                except Exception as e:
                    # Same "don't abort the rest of the fan-out" reasoning as
                    # the send below — see the comment there. Unlike
                    # new_message/new_album, MediaDownloadError (and FloodWait,
                    # above) isn't re-raised here: edit_message has no
                    # past_mode retry wrapper to catch it, so logging and
                    # moving on is already the right behavior.
                    self._logger.error(
                        f"Error while filtering edited message for "
                        f"{outgoing_message.mirror_channel}#{outgoing_message.mirror_id}. "
                        f"{type(e).__name__}: {e}"
                    )
                    continue

                if filter_action is FilterAction.DISCARD:
                    self._logger.info(
                        f"[Edit message]: Message {message_link} was skipped "
                        f"by the filter for chat#{outgoing_message.mirror_channel}"
                    )
                    continue

                # process() is called with a single EventMessage (not an album),
                # so it always routes through _process_message and returns one
                # back — never the EventAlbumMessage half of FilterResult's type.
                assert not isinstance(filtered_message, list)

                async def _do_edit(
                    outgoing_message=outgoing_message,
                    filtered_message=filtered_message,
                ):
                    sends_file = edit_media_allowed and filtered_message.media is not None

                    async def _edit(text, entities):
                        if filtered_message.rich_message is not None:
                            await self._client(functions.messages.EditMessageRequest(
                                peer=outgoing_message.mirror_channel,
                                id=outgoing_message.mirror_id,
                                message="",
                                rich_message=to_input(filtered_message.rich_message),
                            ))
                            return
                        await self._client.edit_message(
                            entity=outgoing_message.mirror_channel,
                            message=outgoing_message.mirror_id,
                            text=text,
                            # `[]`, never `None`: a None would let a client parse_mode
                            # (Telethon defaults to markdown) reformat the raw text.
                            formatting_entities=entities or [],
                            file=filtered_message.media if sends_file else None,
                            link_preview=isinstance(
                                filtered_message.media, types.MessageMediaWebPage
                            ),
                        )

                    try:
                        if isinstance(message.media, (type(None), types.MessageMediaWebPage)):
                            # a text over the limit: its first part, as it was sent (`_send_message_to`)
                            await _edit(*text_parts(filtered_message.message, filtered_message.entities)[0])
                        else:  # a caption: whole, as sent (too long — below)
                            await _edit(filtered_message.message, filtered_message.entities)
                    except errors.MediaCaptionTooLongError:
                        # The new caption doesn't fit. Keep whatever caption
                        # the mirror holds now — empty for one sent via the
                        # caption-split fallback (its text reply isn't
                        # tracked, so it can't be updated), or its previous
                        # caption if the source only now outgrew the limit —
                        # so a media change still reaches it and nothing is
                        # wiped.
                        current = None
                        if sends_file:
                            current = await self._client.get_messages(
                                outgoing_message.mirror_channel,
                                ids=outgoing_message.mirror_id,
                            )
                            if current is None:
                                raise
                        self._logger.warning(
                            f"[Edit message]: caption too long for "
                            f"{outgoing_message.mirror_channel}#{outgoing_message.mirror_id} "
                            f"— keeping the mirror's current caption, text not updated"
                        )
                        if current is None:
                            # No media change to deliver either: re-sending the
                            # current caption would change nothing and only
                            # draw a MessageNotModifiedError.
                            return
                        await _edit(current.message or "", current.entities or [])

                    # The mirror now carries the new source media: record it so
                    # the next caption-only edit is recognised as one.
                    if (
                        (sends_file or filtered_message.rich_message is not None)
                        and current_media_id is not None
                        and current_media_id != outgoing_message.source_media_id
                    ):
                        try:
                            await self._database.update_source_media_id(
                                chat_id,
                                outgoing_message.original_id,
                                outgoing_message.mirror_channel,
                                outgoing_message.mirror_id,
                                current_media_id,
                            )
                        except Exception as e:
                            self._logger.error(
                                f"[Edit message]: media of "
                                f"{outgoing_message.mirror_channel}#{outgoing_message.mirror_id} "
                                f"replaced but NOT recorded in DB: {type(e).__name__}: {e}"
                            )

                # One retry after a FileReferenceExpiredError: refetch the
                # source message for a fresh file_reference (the one grabbed
                # when the edit was dispatched went stale before send), same
                # contract as new_message/new_album's _send_with_reference_refresh.
                #
                # FloodWaitError is deliberately NOT special-cased to propagate
                # here (unlike new_message/new_album): edit_message is only
                # reachable from the live on_edit_message handler and from
                # _sync_broadcast_channel's catch-up loop, neither of which has
                # a retry wrapper for it — propagating would only abort the
                # edit for every other, un-flooded outgoing_message in this
                # same loop, with no compensating benefit. A sibling config
                # (see _config_for_topic's docstring), when one exists, is NOT
                # worth trying either (the `break` below): flood_sleep_threshold
                # =300 means only waits long enough to reach this handler do,
                # and Telegram's edit flood limit isn't scoped per sibling
                # target — an immediate retry on the same client would almost
                # certainly burn another request into the same active flood
                # window.
                target = f"{outgoing_message.mirror_channel}#{outgoing_message.mirror_id}"
                for suffix in ("", " after file_reference refresh"):
                    try:
                        await _do_edit()
                    except errors.MessageNotModifiedError:
                        self._logger.warning(
                            f"Suppressed MessageNotModifiedError for message {target}"
                        )
                    except errors.FileReferenceExpiredError as e:
                        if suffix:
                            self._logger.error(
                                f"Error while editing message {target}{suffix}. "
                                f"{type(e).__name__}: {e}"
                            )
                            break
                        try:
                            fresh_media = await self._refetch_media(
                                chat_id, [message.id], message_link,
                                f"Error while editing message {target}",
                                lambda line, _reason: self._logger.error(line),
                            )
                        except FLOOD_ERRORS as flood:
                            self._logger.error(
                                f"Error while editing message {target}. "
                                f"FileReferenceExpiredError: refetch failed. "
                                f"{type(flood).__name__}: {flood}"
                            )
                            break
                        if fresh_media is None:
                            break
                        filtered_message.media = message.media = fresh_media[0]
                        # (the shared source message too: every remaining
                        # outgoing_message/config copies from `message` — same
                        # reasoning as _send_message_to's apply_fresh_media)
                        continue
                    except FLOOD_ERRORS as e:
                        self._logger.warning(
                            f"FloodWait while editing message {target}{suffix}. "
                            f"{type(e).__name__}: {e}"
                        )
                    except Exception as e:
                        self._logger.error(
                            f"Error while editing message {target}{suffix}. "
                            f"{type(e).__name__}: {e}"
                        )
                    break

                break  # edit each mirror message once regardless of how many configs exist

    async def _as_sent(
        self: "EventProcessor", message: EventMessage, chat_id: int, channel: int,
        config: DirectionConfig, link_cache: dict, to_topic_id: Optional[int], event_type,
    ) -> Optional[EventMessage]:
        """A rich post as it was sent to `channel` (`_send_message_to`, `_filter`):
        its links rewritten, its text flattened, through `config`'s filters (a
        footer in its text and blocks…). No media: nothing re-uploaded. None:
        the filters skip it. For the edit and the history's link pass of a copy."""
        post = self.copy_message(message)
        await self._rewrite_links(post, chat_id, channel, config.fallback_link_url, link_cache, to_topic_id)
        post.message, post.entities = flatten(post.rich_message)
        action, post = await config.filters.process(post, event_type)
        if action is FilterAction.DISCARD:
            return None
        assert not isinstance(post, list)  # one message in, one out
        return post

    async def _edit_regular_copy(
        self: "EventProcessor", chat_id: int, message: EventMessage, message_link: str,
        parts: List[MirrorMessage], config: DirectionConfig, link_cache: dict,
    ) -> None:
        """`edit_message` for a rich post's copy sent as a regular one
        (`_send_rich_to`; `parts`: its rows): each of its texts that differs
        made the edited post's, its photos left as they are. Left as is when
        its texts don't pair with the post's (`richmessage.text_edits`)."""
        channel = parts[0].mirror_channel
        post = await self._as_sent(
            message, chat_id, channel, config, link_cache, config.to_topic_id, events.MessageEdited.Event,
        )
        if post is None:
            return
        copy = [c for c in await self._client.get_messages(channel, ids=sorted(m.mirror_id for m in parts)) if c]
        if not copy:
            self._logger.info(f"[Edit message]: the copy of {message_link} in chat#{channel} is gone — not edited")
            return
        edits = text_edits(post, copy)
        if edits is None:
            self._logger.info(
                f"[Edit message]: {message_link} is a rich post, its copy in chat#{channel} "
                f"is a regular one of other parts — not edited"
            )
            return
        for part, text, entities in edits:
            try:
                await self._client.edit_message(
                    entity=channel, message=part.id, text=text, formatting_entities=entities,
                    link_preview=isinstance(part.media, types.MessageMediaWebPage),
                )
            except errors.MessageNotModifiedError:
                pass  # differed only in what Telegram makes of a text itself
            except errors.MediaCaptionTooLongError:
                # The album's caption the text was sent as: it outgrew it. Kept as
                # it is, as a regular post's (`edit_message`); its other parts edited.
                self._logger.warning(
                    f"[Edit message]: {message_link}'s text no longer fits the caption of "
                    f"chat#{channel}#{part.id} — that part not edited"
                )

    async def _rich_copy(self: "EventProcessor", mirror: MirrorMessage) -> Optional[types.Message]:
        """`mirror`'s message when it's a rich copy (Telegram Premium), else None
        (a regular one, or gone)."""
        copy = await self._client.get_messages(mirror.mirror_channel, ids=mirror.mirror_id)
        return copy if copy is not None and copy.rich_message is not None else None

    @__handle_exceptions
    async def delete_message(
        self: "EventProcessor", chat_id: int, message_ids: List[int]
    ) -> None:
        # A source message deleted almost immediately after posting can race
        # a still in-progress new_message/new_album fan-out for it — wait for
        # any such fan-out to finish before reading the DB, so we see every
        # target it actually reached instead of only the ones tracked so far.
        await self._await_fanouts(chat_id, message_ids)
        # As edit_message's: its own copies only, before the album check.
        deleting_messages = self._own(chat_id, await self._database.get_messages_batch(message_ids, chat_id))
        if not deleting_messages and any(
            not c.disable_delete
            for cfgs in self._chat_mapping.get(chat_id, {}).values()
            for c in cfgs
        ):
            # Maybe an album whose event isn't dispatched yet (see
            # _ALBUM_EVENT_DELAY_SEC); MessageDeleted carries no grouped_id to tell.
            await asyncio.sleep(_ALBUM_EVENT_GRACE_SEC)
            await self._await_fanouts(chat_id, message_ids)
            deleting_messages = self._own(chat_id, await self._database.get_messages_batch(message_ids, chat_id))
        if not deleting_messages:
            self._logger.warning(
                f"[Delete message]: No target messages to delete for chat#{chat_id}"
            )
            return

        self._logger.info(
            f"[Delete message]: Delete {len(message_ids)} messages from {chat_id}"
        )

        deleting_per_channel: Dict[int, List[int]] = {}
        # (channel, topic) -> the source ids whose copies there a dedup direction deletes
        forgetting: Dict[Tuple[int, Optional[int]], List[int]] = {}

        for deleting_message in deleting_messages:
            if deleting_message.source_media_id == LEFT_OUT:
                continue  # its copy is another item's
            configs = self._chat_mapping[chat_id][deleting_message.mirror_channel]
            config = self._config_for_topic(
                configs,
                deleting_message.source_topic_id,
                deleting_message.mirror_topic_id,
                lambda c: c.disable_delete,
            )
            if config is None or config.disable_delete is True:
                continue

            _ch_ids = deleting_per_channel.setdefault(
                deleting_message.mirror_channel, []
            )
            if deleting_message.mirror_id not in _ch_ids:
                _ch_ids.append(deleting_message.mirror_id)
            if config.dedup_hours:
                forgetting.setdefault(
                    (deleting_message.mirror_channel, deleting_message.mirror_topic_id), []
                ).append(deleting_message.original_id)

        done_channels: List[int] = []
        for channel_id, mirror_ids in deleting_per_channel.items():
            try:
                mirror_ids = deleting_per_channel[channel_id] = await self._without_roots(
                    chat_id, channel_id, mirror_ids
                )
                if not mirror_ids:
                    continue
                await self._client.delete_messages(
                    entity=channel_id, message_ids=mirror_ids
                )
            except Exception as e:
                # FloodWaitError is deliberately NOT special-cased to propagate
                # here (unlike new_message/new_album): delete_message is only
                # reachable from the live on_deleted_message handler and from
                # _sync_broadcast_channel's catch-up loop, neither of which has
                # a retry wrapper for it — propagating would only abort the
                # delete for every other, un-flooded channel below, with no
                # compensating benefit. This channel's messages simply stay
                # untracked-as-done, so its rows are left in the DB below for
                # a future delete_message call to retry.
                self._logger.error(
                    f"Error while deleting messages from chat#{channel_id}. "
                    f"{type(e).__name__}: {e}"
                )
                continue
            done_channels.append(channel_id)

        if done_channels:
            try:
                # Scoped by mirror_id (not original_id): a channel reached by
                # more than one topic-scoped direction can hold several rows
                # sharing the same original_id, and only the ones actually
                # deleted from Telegram above (deleting_per_channel) may be
                # purged — a sibling topic's still-live row must survive. One
                # statement covers every done_channels entry.
                await self._database.delete_messages_for_channels_batch(
                    chat_id,
                    {cid: deleting_per_channel[cid] for cid in done_channels},
                )
            except Exception as e:
                self._logger.error(
                    f"Message(s) deleted from Telegram but DB purge failed for "
                    f"chat#{chat_id}, channels {done_channels}: {type(e).__name__}: {e}"
                )
            await self._forget_sent(chat_id, {
                key: ids for key, ids in forgetting.items() if key[0] in done_channels
            })

    async def _forget_sent(
        self: "EventProcessor", chat_id: int,
        forgetting: Dict[Tuple[int, Optional[int]], List[int]],
    ) -> None:
        """``dedup_hours``: the copies deleted — their fingerprints too (the same
        post from another source isn't a repeat of a post the channel lost).
        Each (channel, topic) on its own: one failing doesn't keep the others."""
        for (channel, topic), ids in forgetting.items():
            try:
                await self._database.forget_fingerprints(channel, topic, chat_id, ids)
            except Exception as e:
                self._logger.warning(f"Could not forget a deleted post: {type(e).__name__}: {e}")

    @__handle_exceptions
    async def pin_messages(
        self: "EventProcessor", chat_id: int, message_ids: List[int], pinned: bool
    ) -> None:
        """Pin (or unpin) the copies of `message_ids`, as the source did."""
        async with self._pin_locks[chat_id]:  # an unpin right after its pin: after it
            while chat_id in self.catching_up:  # maybe a missed post, still to be copied
                await asyncio.sleep(_CATCH_UP_LOOK_SEC)
            # As delete_message's: the copies still being sent, an album not dispatched yet.
            await self._await_fanouts(chat_id, message_ids)
            rows = self._own(chat_id, await self._database.get_messages_batch(message_ids, chat_id))
            if {row.original_id for row in rows} != set(message_ids):
                await asyncio.sleep(_ALBUM_EVENT_GRACE_SEC)
                await self._await_fanouts(chat_id, message_ids)
                rows = self._own(chat_id, await self._database.get_messages_batch(message_ids, chat_id))

            per_channel: Dict[int, Set[int]] = {}
            for (channel_id, _, _), mirror_id in self._first_copies(rows).items():
                per_channel.setdefault(channel_id, set()).add(mirror_id)

            action = self._client.pin_message if pinned else self._client.unpin_message
            for channel_id, mirror_ids in per_channel.items():
                try:
                    if pinned:  # the channel's posts in its comments: Telegram pins them itself
                        todo = await self._without_roots(chat_id, channel_id, sorted(mirror_ids))
                    else:
                        todo = sorted(mirror_ids - await self._still_pinned(
                            chat_id, message_ids, channel_id, mirror_ids))
                    for mirror_id in todo:
                        try:
                            await action(channel_id, mirror_id)
                        except (errors.ChatNotModifiedError, errors.MessageIdInvalidError):
                            continue  # already so, or the copy is gone
                        except FLOOD_ERRORS:
                            raise  # the channel's next ones would only meet it too
                        except Exception as e:  # noqa: BLE001 - one's failure: the others go on
                            self._pin_failed(channel_id, pinned, e)
                            continue
                        self._logger.info(f"[{'Pin' if pinned else 'Unpin'} message]: {channel_id}/{mirror_id}")
                except Exception as e:
                    # A flood too: nothing would try it again, the other channels go on.
                    self._pin_failed(channel_id, pinned, e)

    def _pin_failed(self: "EventProcessor", channel_id: int, pinned: bool, error: Exception) -> None:
        self._logger.error(
            f"Error while {'pinning' if pinned else 'unpinning'} messages in chat#{channel_id}, "
            f"run sync_pins (🛠 Инструменты). {type(error).__name__}: {error}"
        )

    @staticmethod
    def _first_copies(rows: List[MirrorMessage]) -> Dict[Tuple[int, Optional[int], int], int]:
        """What a pin goes on: of a post sent in parts, its first one (in each topic)."""
        first: Dict[Tuple[int, Optional[int], int], int] = {}
        for row in rows:
            key = (row.mirror_channel, row.mirror_topic_id, row.original_id)
            first[key] = min(first.get(key, row.mirror_id), row.mirror_id)
        return first

    async def sync_pins(self: "EventProcessor", chat_id: int) -> None:
        """The pins and unpins of `chat_id` missed while the mirror was down. A
        source without pins takes none off: maybe a failed answer (as the task
        ``sync_pins``). Floods propagate."""
        pinned = {m.id for m in await self._client.get_messages(
            chat_id, filter=types.InputMessagesFilterPinned(), limit=None)}
        if not pinned:
            return
        to_pin: Set[int] = set()
        to_unpin: Set[int] = set()
        for channel_id in self._chat_mapping[chat_id]:
            try:
                ours = {m.id for m in await self._client.get_messages(
                    channel_id, filter=types.InputMessagesFilterPinned(), limit=None)}
                rows = await self._database.get_messages_for_channel_pair(chat_id, channel_id)
            except FLOOD_ERRORS:
                raise
            except Exception as e:  # noqa: BLE001 - one channel's failure: the others go on
                self._logger.warning(
                    f"[Pins]: chat#{channel_id} skipped, run sync_pins (🛠 Инструменты): {type(e).__name__}: {e}")
                continue
            for (_, _, original_id), mirror_id in self._first_copies(rows).items():
                if original_id in pinned and mirror_id not in ours:
                    to_pin.add(original_id)
                elif original_id not in pinned and mirror_id in ours:
                    to_unpin.add(original_id)
        if to_pin:
            await self.pin_messages(chat_id, sorted(to_pin), True)
        if to_unpin:
            await self.pin_messages(chat_id, sorted(to_unpin), False)

    async def _still_pinned(
        self: "EventProcessor", chat_id: int, message_ids: List[int], channel_id: int, mirror_ids: Set[int]
    ) -> Set[int]:
        """Of `mirror_ids`, `channel_id`'s copies of the unpinned `message_ids`, the ones another
        item of the album, pinned still, has too (``LEFT_OUT``: one copy for both)."""
        near = {i + d for i in message_ids for d in range(-9, 10)} - set(message_ids)  # an album: up to 10
        shared = [row for row in await self._database.get_messages_batch(sorted(near), chat_id)
                  if row.mirror_channel == channel_id and row.mirror_id in mirror_ids]
        if not shared:
            return set()
        items = await self._client.get_messages(chat_id, ids=sorted({row.original_id for row in shared}))
        still = {m.id for m in items if m and m.pinned}
        return {row.mirror_id for row in shared if row.original_id in still}


class NoticeLogHandler(logging.Handler):
    """Sends WARNING+ log records to the panel's admins (``BotNotifier``).

    Identical messages (by text) are accumulated for _DEBOUNCE seconds,
    then sent once with ×N count. After sending, the same text is suppressed
    for _COOLDOWN seconds (total window ~60 s). At most _PER_MINUTE notices a
    minute (and _MAX_IN_FLIGHT sends under way): past it they're counted, and the
    next one says how many were held back — or a notice of its own a minute
    later when no other comes (the journal has them all). A burst can't flood
    the panel's chat, and isn't lost from sight either.
    """

    _DEBOUNCE = 5   # seconds to accumulate before sending
    _COOLDOWN = 55  # seconds of suppression after send (total ~60 s)
    _MAX_IN_FLIGHT = 10  # sends still under way; past it a burst is dropped
    _PER_MINUTE = 10
    _HELD_BACK_SEC = 60  # no notice after a burst: the count held back is told by itself

    _PREFIXES = {
        logging.WARNING:  "⚠️ Предупреждение",
        logging.ERROR:    "‼️ Ошибка",
        logging.CRITICAL: "🚨 Критично",
    }

    def __init__(self, notifier: BotNotifier, loop: asyncio.AbstractEventLoop) -> None:
        super().__init__(logging.WARNING)
        self._notifier = notifier
        self._loop = loop
        self._counts: dict = {}
        self._timers: dict = {}
        self._cooldown_until: dict = {}
        self._tasks: set = set()  # keep strong refs to in-flight send tasks
        self._sent_at: collections.deque = collections.deque()
        self._held_back = 0
        self._held_timer: Optional[asyncio.TimerHandle] = None

    def _format_record(self, record: logging.LogRecord) -> str:
        prefix = self._PREFIXES.get(record.levelno, "⚠️ Предупреждение")
        return f"{prefix}: {record.getMessage()}"

    def emit(self, record: logging.LogRecord) -> None:
        if record.name.startswith("telemirror.notify"):
            return  # a notice's own trouble: never a notice about it
        if getattr(record, "notice", True) is False:
            return  # told another way (the not-copied posts' summary)
        try:
            text = self._format_record(record)
        except Exception:
            self.handleError(record)
            return
        try:
            self._loop.call_soon_threadsafe(self._enqueue, text)  # thread-safe dispatch
        except RuntimeError:
            pass  # loop already closed (shutdown) — nothing we can do

    def _prune_cooldowns(self) -> None:
        """Drop expired cooldown entries so one-off messages don't leak."""
        now = self._loop.time()
        for text in [t for t, until in self._cooldown_until.items() if until <= now]:
            del self._cooldown_until[text]

    def _enqueue(self, text: str) -> None:
        """Runs in the event-loop thread — dict ops are safe here."""
        self._prune_cooldowns()
        if self._cooldown_until.get(text, 0) > self._loop.time():
            return  # within the suppression window

        self._counts[text] = self._counts.get(text, 0) + 1

        if text not in self._timers:  # only first occurrence schedules the send
            self._timers[text] = self._loop.call_later(self._DEBOUNCE, self._send, text)

    def _within_rate(self) -> bool:
        now = self._loop.time()
        while self._sent_at and now - self._sent_at[0] > 60:
            self._sent_at.popleft()
        if len(self._sent_at) >= self._PER_MINUTE:
            return False
        self._sent_at.append(now)
        return True

    def _can_send(self) -> bool:
        return (not self._loop.is_closed() and len(self._tasks) < self._MAX_IN_FLIGHT
                and self._within_rate())

    def _dispatch(self, msg: str) -> None:
        task = self._loop.create_task(self._notifier.send(msg))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def _hold_back(self) -> None:
        """Not sent (the rate, the sends still under way): counted, and told
        with the next notice — or by itself a minute later, if none comes."""
        self._held_back += 1
        if self._held_timer is None and not self._loop.is_closed():
            self._held_timer = self._loop.call_later(self._HELD_BACK_SEC, self._send_held_back)

    def _held_back_line(self, lead: bool) -> str:
        """The count held back: a notice of its own (``lead``), or after another's text."""
        what = f"{self._held_back} сообщ. не отправлено, чтобы не засыпать чат, — они в журнале."
        return f"⚠️ Ещё {what}" if lead else f"…и ещё {what}"

    def _send_held_back(self) -> None:
        self._held_timer = None
        if not self._held_back:
            return  # a notice since has told them
        if not self._can_send():
            self._held_timer = self._loop.call_later(self._HELD_BACK_SEC, self._send_held_back)
            return
        msg = self._held_back_line(lead=True)
        self._held_back = 0
        self._dispatch(msg)

    def _send(self, text: str) -> None:
        count = self._counts.pop(text, 1)
        self._timers.pop(text, None)
        self._cooldown_until[text] = self._loop.time() + self._COOLDOWN
        if not self._can_send():
            self._hold_back()
            return
        msg = f"{text} (×{count})" if count > 1 else text
        if self._held_back:
            msg += "\n\n" + self._held_back_line(lead=False)
            self._held_back = 0
        self._dispatch(msg)

    async def aclose(self) -> None:
        """Detached (the mirror is stopping): what still waits out its debounce
        goes now, past the rate (a ban's notice is logged just before the stop,
        often after a burst), the count held back too — in one notice: a burst
        of them would be refused by Telegram past its per-chat limit, likely
        the ban's, logged last (so it leads, and a cut trims the oldest). The
        sends under way are waited for (each request has its own timeout);
        then ``close``."""
        await asyncio.sleep(0)  # the records emitted just before: _enqueue'd
        lines = []
        for text in reversed(list(self._timers)):
            self._timers.pop(text).cancel()  # told here: not again by its timer during the wait
            count = self._counts.pop(text, 1)
            lines.append(f"{text} (×{count})" if count > 1 else text)
        if self._held_back:
            lines.append(self._held_back_line(lead=not lines))
            self._held_back = 0
        if lines:
            self._dispatch("\n\n".join(lines))
        if self._tasks:
            await asyncio.wait(self._tasks)
        self.close()

    def close(self) -> None:
        """Detached (the mirror is stopping): drop the pending debounced sends."""
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        self._counts.clear()
        if self._held_timer is not None:
            self._held_timer.cancel()
            self._held_timer = None
        super().close()


class EventHandlers:
    def __init__(
        self: "EventHandlers",
        client: TelegramClient,
        chats: List[int],
        processor: EventProcessor,
        notifier: Optional[BotNotifier] = None,
        broadcast_channel: Optional[int] = None,
    ) -> None:
        """Message event handler

        Args:
            client (`TelegramClient`): The client whose updates are observed
            chats (`List[int]`): List of chats to be observed
            processor (`EventProcessor`): Event processor
            notifier (`BotNotifier`, optional): The panel's admins — private
                messages to the account are reported to them
            broadcast_channel (`int`, optional): Its pins stay its own, as in `sync_pins`
        """
        client.add_event_handler(self.on_new_message, events.NewMessage(chats=chats))
        client.add_event_handler(self.on_album, events.Album(chats=chats))
        client.add_event_handler(
            self.on_edit_message, events.MessageEdited(chats=chats)
        )
        client.add_event_handler(
            self.on_deleted_message, events.MessageDeleted(chats=chats)
        )
        self._pin_chats = set(chats) - {broadcast_channel}
        client.add_event_handler(
            self.on_pinned_messages, events.Raw(types.UpdatePinnedChannelMessages)
        )
        self._processor = processor
        self._notifier = notifier

        if notifier is not None:
            client.add_event_handler(
                self.on_private_message,
                events.NewMessage(incoming=True, func=lambda e: e.is_private),
            )

    async def on_private_message(
        self: "EventHandlers", event: events.NewMessage.Event
    ) -> None:
        """Tell the panel's admins about an incoming private message."""
        try:
            sender_obj = await event.get_sender()
            # sender-controlled — collapse whitespace and cap length so it
            # can't break or spam the notice (sent as plain text: no markup).
            name = " ".join((utils.get_display_name(sender_obj) or "").split())[:100]
            username = f"@{sender_obj.username}" if getattr(sender_obj, "username", None) else "без @имени"
            assert self._notifier is not None  # the handler is added only with one
            await self._notifier.send(f"📩 Аккаунту написали в личку: {name} ({username})")
        except Exception as e:
            # Unlike every other handler here, this one doesn't go through
            # EventProcessor.__handle_exceptions — log through the same
            # logger it uses so a failure still reaches the admins via
            # NoticeLogHandler, instead of only Telethon's own default
            # per-handler logging (a different logger, never attached to it).
            self._processor.logger.error(
                f"Error while reporting a private message. {type(e).__name__}: {e}"
            )

    def event_message_link(self: "EventHandlers", event: EventLike) -> str:
        """Link to a new or edited message, or to an album's first one."""
        message = event.messages[0] if isinstance(event, events.Album.Event) else event.message
        return private_message_link(event.chat_id, message.id)

    async def on_new_message(
        self: "EventHandlers", event: events.NewMessage.Event
    ) -> None:
        """NewMessage event handler"""

        # Skip albums
        if hasattr(event, "grouped_id") and event.grouped_id is not None:
            return

        incoming_chat_id: int = event.chat_id
        incoming_message: EventMessage = event.message
        incoming_message_link: str = self.event_message_link(event)

        await self._processor.new_message(
            chat_id=incoming_chat_id,
            message=incoming_message,
            message_link=incoming_message_link,
        )

    async def on_album(self: "EventHandlers", event: events.Album.Event) -> None:
        """Album event handler"""

        incoming_chat_id: int = event.chat_id
        incoming_album: EventAlbumMessage = event.messages
        incoming_album_link: str = self.event_message_link(event)

        await self._processor.new_album(
            chat_id=incoming_chat_id,
            album=incoming_album,
            album_link=incoming_album_link,
        )

    async def on_edit_message(
        self: "EventHandlers", event: events.MessageEdited.Event
    ) -> None:
        """MessageEdited event handler"""

        # Skip updates with edit_hide attribute (reactions and so on...)
        if event.message.edit_hide is True:
            return

        incoming_chat_id: int = event.chat_id
        incoming_message: EventMessage = event.message
        incoming_message_link: str = self.event_message_link(event)

        await self._processor.edit_message(
            chat_id=incoming_chat_id,
            message=incoming_message,
            message_link=incoming_message_link,
        )

    async def on_deleted_message(
        self: "EventHandlers", event: events.MessageDeleted.Event
    ) -> None:
        """MessageDeleted event handler"""

        incoming_chat_id: int = event.chat_id
        deleted_ids: List[int] = event.deleted_ids

        await self._processor.delete_message(
            chat_id=incoming_chat_id, message_ids=deleted_ids
        )

    async def on_pinned_messages(
        self: "EventHandlers", update: types.UpdatePinnedChannelMessages
    ) -> None:
        """A source's pin or unpin"""
        chat_id = utils.get_peer_id(types.PeerChannel(update.channel_id))
        if chat_id in self._pin_chats:
            await self._processor.pin_messages(chat_id, update.messages, bool(update.pinned))


class Mirroring:
    CONNECT_TIMEOUT_SEC = 30
    # The watchdog's probe (telegram_client.connection_probe — what each means there)
    WATCHDOG_DISCONNECT_GRACE_SEC = telegram_client.WATCHDOG_DISCONNECT_GRACE_SEC
    WATCHDOG_PROBE_TIMEOUT_SEC = telegram_client.WATCHDOG_PROBE_TIMEOUT_SEC
    WATCHDOG_PROBE_FAIL_STREAK = telegram_client.WATCHDOG_PROBE_FAIL_STREAK
    # No update of any kind for this long (while otherwise healthy) → warn (the
    # panel's admins get it). Not a restart: a genuinely quiet feed looks the same.
    WATCHDOG_SILENCE_WARN_SEC = 7200
    # How often the sink's files are written, the panel's requests handled and
    # the not-copied-posts notice (at most once a minute) sent.
    SINK_TICK_SEC = 15
    # The last notices at a stop (the not-copied posts, the log's): at most this
    # long all together — disconnect's ≤10 s on top stays within systemd's 90 s
    # to stop (TimeoutStopSec isn't set), so a hung Bot API doesn't get it killed.
    STOP_NOTICES_SEC = 60
    # At a start: the sources' posts since the mirror was last up (a restart,
    # a crash, a history replay's pause, ⏹), at most this far back — copied
    # then; the ones it copied already are skipped (``already_mirrored``).
    CATCH_UP_MAX_SEC = 7 * 24 * 3600
    # …and their pins, after being down this long: not at every nightly restart.
    PINS_DOWN_SEC = 600

    def __init__(
        self: "Mirroring",
        chat_mapping: Dict[int, Dict[int, List[DirectionConfig]]],
        database: Database,
        client: TelegramClient,
        logger: logging.Logger,
        broadcast_channel: Optional[int] = None,
        notifier: Optional[BotNotifier] = None,
        chat_names_key: Optional[str] = None,
        sink: Optional[LiveSink] = None,
        history: Optional[Callable[[TelegramClient, "EventProcessor"], Coroutine[Any, Any, None]]] = None,
        others: Sequence["Mirroring"] = (),
    ) -> None:
        """Configure channels mirroring

        Args:
            chat_mapping (`Dict[int, Dict[int, List[DirectionConfig]]]`): Chats mappings
            database (`Database`): Message IDs storage
            client (`TelegramClient`): The account: receives and sends
            logger (`logging.Logger`): Logger
            broadcast_channel (`int`, optional): Broadcast channel ID to sync on startup.
            notifier (`BotNotifier`, optional): The panel's admins: they get the
                mirror's warnings and errors and its account's private messages.
            chat_names_key (`str`, optional): The project whose ``chats.json``
                gets the chats' titles at start (the panel shows them).
            sink (`LiveSink`, optional): The project's counters and posts to
                copy again; the panel's requests to copy them are handled here.
            history (optional): Run in the background once signed in, stopped
                with the mirror — the history copied at a drip's pace
                (``telemirror.past.drip_history``).
            others (optional): The other projects on this session
                (``telemirror.live``): each its own mirror — handlers, sink,
                notices, history — on this one's client; the connection, the
                watchdog and the account's private messages are this one's.
        """
        set_album_event_timeout(delay_sec=_ALBUM_EVENT_DELAY_SEC)

        self._chat_mapping = chat_mapping
        self._chat_names_key = chat_names_key
        self._database = database
        self._client = client
        self._broadcast_channel = broadcast_channel
        self._pin_tasks: Set[asyncio.Task] = set()  # strong refs, see `_retry`
        self._notifier = notifier
        self._sink = sink
        self._history = history
        self._others = list(others)
        # {source: when it was last seen up} (``live_seen_path``), and the
        # sources whose catch-up isn't through: their time stays put.
        self._seen_at: Dict[int, float] = {}
        self._behind: Set[int] = set()

        self._processor = EventProcessor(
            chat_mapping=chat_mapping,
            database=database,
            client=client,
            logger=logger,
            sink=sink,
        )
        self._logger = logger
        self._last_update_ts = time.monotonic()

    async def run(self: "Mirroring") -> None:
        for m in (self, *self._others):
            m._logger.info(f"Channels mirroring config:\n{m.stringify_config()}")
        await self.__connect_client(self._client)

    def stringify_config(self: "Mirroring") -> str:
        """Stringify mirror config"""
        mirror_mapping = "\n".join(
            f"{source} -> {', '.join(f'{t} [{cfgs}]' for t, cfgs in targets.items())}"
            for source, targets in self._chat_mapping.items()
        )

        return f"Mirror mapping: \n{mirror_mapping}\nUsing database: {self._database}\n"

    async def _sync_broadcast_channel(
        self: "Mirroring", client: TelegramClient
    ) -> None:
        """Startup catch-up sync of the broadcast channel.

        Idempotent: a message is (re-)processed only when it is new or its
        ``edit_date`` advanced past what was last synced (`broadcast_sync`
        table). A restart on an already-synced channel re-sends/edits ~0
        messages, but still pages through the whole history (`iter_messages`,
        ~1 request per 100 messages).

        - Sends messages not yet mirrored.
        - Edits mirrors whose source was edited while the bot was offline.
        - Deletes mirrors whose source no longer exists — asked again by id
          first: a post a history page skipped (an API hiccup) isn't gone.

        Streams `iter_messages` in one pass — only message IDs are held in
        memory, never the full history.

        When `broadcast_sync` is empty every post goes through `new_message`,
        whose own per-target dedup (`already_mirrored`) skips targets that
        still hold a mirror — so a reset table (e.g. by
        `telemirror.tasks.clear_channels`) re-delivers posts only to the targets
        that lost them.

        A message is marked synced regardless of send outcome; a rare failed
        first-time send won't auto-retry — clear the `broadcast_sync` rows for
        the channel to force a re-sync.

        `broadcast_sync` is keyed by source channel, not by target: a broadcast
        target added later is NOT backfilled by this sync.
        """
        bc = self._broadcast_channel
        assert bc is not None, "_sync_broadcast_channel requires broadcast_channel to be configured"
        self._logger.info(f"[Sync broadcast]: starting sync for channel#{bc}")

        synced = await self._database.get_broadcast_sync(bc)  # {msg_id: edit_ts|None}
        seen: set[int] = set()
        sent = edited = 0

        def _msg_link(msg_id: int) -> str:
            return private_message_link(bc, msg_id)

        def _edit_ts(msg: types.Message) -> Optional[int]:
            return int(msg.edit_date.timestamp()) if msg.edit_date else None

        async for group in iter_message_groups(
            client.iter_messages(bc, reverse=True)
        ):
            items = group if isinstance(group, list) else [group]
            first = items[0]
            seen.update(m.id for m in items)
            if first.id not in synced:
                if isinstance(group, list):
                    await self._processor.new_album(bc, items, _msg_link(first.id))
                else:
                    await self._processor.new_message(bc, first, _msg_link(first.id))
                await self._database.set_broadcast_sync(bc, {m.id: _edit_ts(m) for m in items})
                sent += 1
                continue
            for m in items:
                ets = _edit_ts(m)
                if ets is not None and ets > (synced.get(m.id) or 0):
                    await self._processor.edit_message(bc, m, _msg_link(m.id))
                    await self._database.set_broadcast_sync(bc, {m.id: ets})
                    edited += 1

        deleted = list(synced.keys() - seen)
        if deleted:
            # get_messages(ids=…) answers None (or MessageEmpty) for a gone id.
            found = await client.get_messages(bc, ids=deleted)
            gone = {i for i, m in zip(deleted, found, strict=True)
                    if m is None or isinstance(m, types.MessageEmpty)}
            kept = [i for i in deleted if i not in gone]
            if kept:  # harmless now: info, not a notice to the admins
                self._logger.info(
                    f"[Sync broadcast]: {len(kept)} message(s) missing from the history "
                    f"walk still exist — not deleted: {kept[:10]}"
                )
            deleted = [i for i in deleted if i in gone]
        if deleted:
            self._logger.info(
                f"[Sync broadcast]: deleting {len(deleted)} removed message(s)"
            )
            await self._processor.delete_message(bc, deleted)
            await self._database.delete_broadcast_sync(bc, deleted)

        self._logger.info(
            f"[Sync broadcast]: done — {sent} sent, {edited} edited, "
            f"{len(deleted)} deleted"
        )

    async def _save_chat_names(self: "Mirroring", client: TelegramClient) -> None:
        """The titles of the configured chats → the project's ``chats.json``,
        from one ``get_dialogs`` (a chat the account isn't in has no title).
        A failure is only a warning: the names are for the panel."""
        ids = set(self._chat_mapping)
        for targets in self._chat_mapping.values():
            ids.update(targets)
        if self._broadcast_channel:
            ids.add(self._broadcast_channel)
        try:
            dialogs = await client.get_dialogs()
            names = {
                pid: utils.get_display_name(d.entity)
                for d in dialogs
                if (pid := utils.get_peer_id(d.entity)) in ids
            }
            assert self._chat_names_key  # called only with one
            save_chat_names(self._chat_names_key, names)
        except Exception as e:
            self._logger.warning(
                f"Could not save chat titles for the panel: {type(e).__name__}: {e}"
            )

    def _seen(self: "Mirroring", client: TelegramClient) -> None:
        """Connected now: each source's next catch-up starts here
        (``live_seen_path``) — but one whose catch-up isn't through
        (``_behind``). Disconnected: nothing — the posts of an outage are the
        next start's. A file that can't be written is logged."""
        assert self._sink is not None
        if not telegram_client.transport_up(client):
            return
        now = time.time()
        self._seen_at = {s: self._seen_at[s] if s in self._behind else now for s in self._chat_mapping}
        try:
            write_json(live_seen_path(self._sink.key), {str(s): t for s, t in self._seen_at.items()})
        except OSError as e:
            self._logger.error(f"Could not save when the mirror was last up: {type(e).__name__}: {e}")

    async def _catch_up(self: "Mirroring", client: TelegramClient) -> None:
        """The posts each source in ``_behind`` got while this mirror was down —
        since its seen time (at most ``CATCH_UP_MAX_SEC`` back) up to the
        newest one now; the newer ones are the live handlers' (registered
        before; a post both get goes out once: ``_after_fanouts``). Telegram
        asking to wait: the source goes on after the wait from the post it
        stopped at — kept off the sink meanwhile (``_floods_retried``). A
        source that fails otherwise is skipped (logged) and stays behind: the
        next start tries it again."""
        token = _floods_retried.set(True)
        try:
            caught = 0
            sources = [s for s in self._chat_mapping if s in self._behind]
            # comments last: they wait for their channel (``catching_up``)
            comments = {s for s in sources if any(
                c.comments_of is not None for cfgs in self._chat_mapping[s].values() for c in cfgs)}
            sources.sort(key=lambda s: s in comments)
            # not the comments' pins: thousands, Telegram's own
            pins = {s for s in sources if s not in comments and time.time() - self._seen_at[s] > self.PINS_DOWN_SEC}
            copied: List[int] = []  # …of them, with the posts gone through
            done_id = 0  # the source's last post gone through: a flood goes on past it
            # every source's window counted now: a long flood on one doesn't move any
            floor = time.time() - self.CATCH_UP_MAX_SEC
            starts = {s: datetime.fromtimestamp(max(self._seen_at[s], floor), timezone.utc) for s in sources}
            while sources:
                source = sources[0]
                start = starts[source]
                try:
                    newest = await client.get_messages(source, limit=1)
                    if newest and newest[0].grouped_id and newest[0].date is not None \
                            and time.time() - newest[0].date.timestamp() < _ALBUM_EDIT_RACE_WINDOW_SEC:
                        # an album just posted, maybe still coming in: read once it's
                        # whole, or its first items go alone and the live album is skipped
                        await asyncio.sleep(_ALBUM_EVENT_GRACE_SEC)
                        newest = await client.get_messages(source, limit=1)
                    if newest:
                        async for group in iter_message_groups(client.iter_messages(
                            source, offset_date=start, reverse=True, min_id=done_id, max_id=newest[0].id + 1
                        )):
                            items = group if isinstance(group, list) else [group]
                            link = private_message_link(source, items[0].id)
                            if isinstance(group, list):
                                await self._processor.new_album(source, items, link)
                            else:
                                await self._processor.new_message(source, group, link)
                            done_id = max(m.id for m in items)
                            caught += 1
                    if source in pins:
                        copied.append(source)  # behind till its pins are done
                    else:
                        self._behind.discard(source)
                except FLOOD_ERRORS as e:
                    self._logger.info(f"[Catch-up]: Telegram asks to wait {e.seconds} s — chat#{source} goes on then")
                    await asyncio.sleep(e.seconds)
                    continue
                except Exception as e:  # noqa: BLE001 - one source's failure: the others go on
                    self._logger.warning(f"[Catch-up]: chat#{source} skipped: {type(e).__name__}: {e}")
                sources.pop(0)
                self._processor.catching_up.discard(source)
                done_id = 0
            if caught:
                self._logger.info(f"[Catch-up]: {caught} post(s) from while the mirror was down gone through")
            for source in copied:  # after every source's posts: a flood on pins doesn't hold them up
                await self._catch_up_pins(source)
                self._behind.discard(source)
        finally:
            self._processor.catching_up.clear()
            _floods_retried.reset(token)

    async def _catch_up_pins(self: "Mirroring", source: int) -> None:
        while True:
            try:
                return await self._processor.sync_pins(source)
            except FLOOD_ERRORS as e:
                self._logger.info(f"[Pins]: Telegram asks to wait {e.seconds} s — chat#{source} goes on then")
                await asyncio.sleep(e.seconds)
            except Exception as e:  # noqa: BLE001 - one source's failure: the others go on
                self._logger.warning(
                    f"[Pins]: chat#{source} skipped, run sync_pins (🛠 Инструменты): {type(e).__name__}: {e}")
                return

    async def _sink_loop(self: "Mirroring", client: TelegramClient) -> None:
        while True:
            await asyncio.sleep(self.SINK_TICK_SEC)
            self._seen(client)
            try:
                await self._handle_requests(client)
                assert self._sink is not None  # run only with one
                await self._sink.tick()
            except Exception as e:  # noqa: BLE001 - try again next tick
                self._logger.error(f"[Retry]: {type(e).__name__}: {e}", exc_info=True)

    async def _handle_requests(self: "Mirroring", client: TelegramClient) -> None:
        """The panel's requests: copy a post again, all of them, forget them."""
        sink = self._sink
        assert sink is not None
        flooded = False  # the copies stop; a 🗑 taken with them still runs
        for request in take_requests(sink.key):
            if request == CLEAR:
                sink.failed.clear()
                continue
            if flooded:
                continue
            entries = sink.failed.entries if request == ALL else [e for e in [sink.failed.get(request)] if e]
            for entry in entries:
                try:
                    await self._retry(client, entry)
                except FLOOD_ERRORS as e:
                    self._logger.warning(
                        f"[Retry]: Telegram asks to wait {e.seconds} s — stopped; "
                        f"the posts left stay in the list, try again later"
                    )
                    flooded = True
                    break

    async def _retry(self: "Mirroring", client: TelegramClient, entry: dict) -> None:
        """The post again, from the source: the channels that have it already
        are skipped (``already_mirrored``); it fails again — back in the list."""
        assert self._sink is not None
        chat, ids, link = entry["chat"], entry["ids"], entry["link"]
        try:
            messages = [m for m in await client.get_messages(chat, ids=ids) if m is not None]
        except FLOOD_ERRORS:
            raise
        except Exception as e:
            self._logger.warning(f"[Retry]: can't read {link} in the source: {type(e).__name__}: {e}")
            return
        if not messages:
            self._sink.failed.drop(entry["id"])  # its failure stays counted: it was one
            self._logger.info(f"[Retry]: {link} is gone from the source — forgotten")
            return
        # Its outcome adds it back if it fails again (under the id of what's
        # left of it, for an album whose first item is gone), and counts instead
        # of its last failure.
        self._sink.retrying(entry)
        self._logger.info(f"[Retry]: {link}")
        if len(ids) > 1:
            await self._processor.new_album(chat_id=chat, album=messages, album_link=link)
        else:
            await self._processor.new_message(chat_id=chat, message=messages[0], message_link=link)
        # Pinned while it had no copy. Not awaited: it may wait for the catch-up, the sink's loop mustn't.
        if chat != self._broadcast_channel and (pinned := [m.id for m in messages if m.pinned]):
            task = asyncio.create_task(self._processor.pin_messages(chat, pinned, True))
            self._pin_tasks.add(task)
            task.add_done_callback(self._pin_tasks.discard)

    async def __connect_client(self: "Mirroring", client: TelegramClient) -> None:
        mirrors = [self, *self._others]
        watchdog_task: Optional[asyncio.Task] = None
        tasks: List[asyncio.Task] = []
        # (handler, its logger): this one's on "telemirror", the others' on their own
        log_handlers: List[Tuple[NoticeLogHandler, logging.Logger]] = []
        try:
            # First of all: the notices go through the panel's bot, not the
            # account — a refused sign-in or a ban reaches the admins too.
            for m in mirrors:
                if m._notifier is not None:
                    handler = NoticeLogHandler(m._notifier, asyncio.get_running_loop())
                    log_logger = logging.getLogger("telemirror") if m is self else m._logger
                    log_logger.addHandler(handler)
                    log_handlers.append((handler, log_logger))

            await connect_with_timeout(client, self.CONNECT_TIMEOUT_SEC)

            await logged_in(client, self._logger)

            # Auth confirmed — the service is up. Tell systemd (Type=notify) now,
            # before the potentially slow broadcast sync, and start pinging the
            # watchdog so a later hang gets us killed + restarted.
            sdnotify.notify("READY=1")
            watchdog_task = asyncio.create_task(
                sdnotify.watchdog_loop(self.__watchdog_probe(client))
            )

            # Register handlers BEFORE the broadcast sync: Telethon dispatches an
            # update to whatever is in `_event_builders` at the moment it arrives,
            # not a snapshot from when it was received — a handler added only
            # after the (potentially long) sync finishes would silently and
            # permanently miss any live update on ANY mirrored source channel
            # that arrived during the sync window. The trade-off this accepts is
            # narrower: a live broadcast-channel post arriving mid-sync could be
            # both dispatched live and picked up by the sync's own history walk,
            # sending it twice — a visible duplicate, not a silent loss.
            for m in mirrors:
                EventHandlers(
                    client=client,
                    chats=list(m._chat_mapping.keys()),
                    processor=m._processor,
                    # the account's private messages: told once
                    notifier=self._notifier if m is self else None,
                    broadcast_channel=m._broadcast_channel,
                )

            for m in mirrors:
                if m._sink is not None:
                    # read before its first tick writes it; a source never seen
                    # (a first start, a new direction) has nothing to catch up
                    m._seen_at = load_live_seen(m._sink.key)
                    m._behind = {s for s in m._chat_mapping if s in m._seen_at and s != m._broadcast_channel}
                    m._processor.catching_up = set(m._behind)
                    if m._behind:  # the broadcast channel: _sync_broadcast_channel's
                        tasks.append(asyncio.create_task(m._catch_up(client)))
                    tasks.append(asyncio.create_task(m._sink_loop(client)))
                if m._history is not None:
                    tasks.append(asyncio.create_task(m._history(client, m._processor)))

            for m in mirrors:
                if m._chat_names_key:
                    await m._save_chat_names(client)

            for m in mirrors:
                if m._broadcast_channel:
                    try:
                        await m._sync_broadcast_channel(client)
                    except Exception as e:
                        m._logger.error(
                            f"[Sync broadcast]: failed, live mirroring will continue. "
                            f"{type(e).__name__}: {e}",
                            exc_info=True,
                        )

            await client.run_until_disconnected()
        except (errors.UserDeactivatedBanError, errors.UserDeactivatedError):
            self._logger.critical(
                "Account banned/deactivated by Telegram. "
                "See https://github.com/lonamiwebs/telethon/issues/824"
            )
        except errors.PhoneNumberBannedError:
            self._logger.critical(
                "Phone number banned/deactivated by Telegram. "
                "See https://github.com/lonamiwebs/telethon/issues/824"
            )
        except (errors.SessionExpiredError, errors.SessionRevokedError):
            self._logger.critical(
                "The user's session has expired, "
                "sign in again (python -m telemirror.login)"
            )
        finally:
            if watchdog_task is not None:
                await cancel_and_await(watchdog_task)
            for task in tasks:
                await cancel_and_await(task)
            if watchdog_task is not None:  # it was up (signed in): seen till now
                for m in mirrors:
                    if m._sink is not None:
                        m._seen(client)
            sdnotify.notify("STOPPING=1")
            for m in mirrors:
                m._processor.stop()
            try:
                # Cancels the posts still under way: their outcomes («зеркало
                # остановилось») reach the sink before it's written.
                await client.disconnect()
            finally:
                # An album dispatched only _ALBUM_EVENT_DELAY_SEC after its last
                # item (an update): one that came just before the stop is
                # dispatched now — and recorded as cut off before the files.
                album_due = self._last_update_ts + _ALBUM_EVENT_GRACE_SEC - time.monotonic()
                if album_due > 0:
                    try:
                        await asyncio.sleep(album_due)
                    except asyncio.CancelledError:
                        pass  # a second SIGTERM: the rest of the stop still runs
                for m in mirrors:
                    await m._processor.cancel_fanouts()  # …and the albums
                sinks = [m._sink for m in mirrors if m._sink is not None]
                for sink in sinks:
                    # The files first, whatever becomes of the notices: cut by the
                    # deadline, or by a second SIGTERM before they've even started.
                    sink.close()
                try:
                    # One deadline for the last notices, within systemd's 90 s to stop.
                    await asyncio.wait_for(asyncio.gather(
                        *(sink.aclose() for sink in sinks),
                        *(handler.aclose() for handler, _ in log_handlers),
                    ), self.STOP_NOTICES_SEC)
                except asyncio.TimeoutError:
                    self._logger.info("The last notices didn't go out in time")
                finally:
                    for handler, log_logger in log_handlers:
                        log_logger.removeHandler(handler)
                        handler.close()

    def __watchdog_probe(
        self: "Mirroring", client: TelegramClient
    ) -> Callable[[], Awaitable[bool]]:
        """``telegram_client.connection_probe`` with this class's limits, and
        long silence on top: a stalled update *dispatch* while requests still
        work can't be told from a genuinely quiet feed, so it only warns (the
        admins get it), never restarts."""
        last_silence_warn = 0.0
        self._last_update_ts = time.monotonic()

        async def _bump_last_update(_event) -> None:
            self._last_update_ts = time.monotonic()

        client.add_event_handler(_bump_last_update, events.Raw)

        def warn_on_silence() -> None:
            nonlocal last_silence_warn
            silent_for = time.monotonic() - self._last_update_ts
            if (
                silent_for > self.WATCHDOG_SILENCE_WARN_SEC
                and time.monotonic() - last_silence_warn > self.WATCHDOG_SILENCE_WARN_SEC
            ):
                last_silence_warn = time.monotonic()
                self._logger.warning(
                    "watchdog: no update in %.0f min — feed quiet or dispatch stalled",
                    silent_for / 60,
                )

        return telegram_client.connection_probe(
            client, self._logger,
            grace_sec=self.WATCHDOG_DISCONNECT_GRACE_SEC,
            timeout_sec=self.WATCHDOG_PROBE_TIMEOUT_SEC,
            fail_streak=self.WATCHDOG_PROBE_FAIL_STREAK,
            on_healthy=warn_on_silence,
        )
