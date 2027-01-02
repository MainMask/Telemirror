"""Shared media helpers for filters that re-upload a message's media."""

import asyncio
import contextvars
import errno
import logging
import os
import shutil
import tempfile
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, contextmanager
from functools import wraps
from typing import Any, Awaitable, Callable, Optional

from telethon import errors, utils
from telethon.tl import types

from ..hints import EventMessage
from ..misc.links import private_message_link
from ..misc.telegram_client import FLOOD_ERRORS, CdnRedirectError, is_collapsed_server_error
from .base import FilterAction, FilterResult

logger = logging.getLogger(__name__)

# Telegram upload limit for accounts without a Premium subscription.
# Larger files can't be re-uploaded through this session. Not 2 GiB: 4000 parts
# of 512 KiB (``upload_max_fileparts_default``) — a file between the two failed.
UPLOAD_LIMIT_BYTES = 4000 * 512 * 1024

# With less free, the disk is taken for full (the database is on it too) and
# nothing is downloaded. What's left of it after a file within the upload limit
# (~0.9 GB) stays free after any file.
DISK_MIN_FREE = 3 * 10**9
_DISK_POLL_SEC = 60
_LIVE_DISK_WAIT_SEC = 1800  # the live mirror then loses the post; past_mode waits on

# ~20 min of retries across 7 attempts. past_mode adds its own outer retry loop;
# the live mirror relies on this budget alone before it degrades to the original.
_DOWNLOAD_RETRY_DELAYS = (15, 45, 90, 180, 300, 600)  # seconds between attempts

# True while past_mode is replaying: a filter that still can't download re-raises
# MediaDownloadError so the checkpoint stays put and the message is retried.
# False (live mirror): the filter mirrors the original instead of dropping it.
# Set per message by EventProcessor; asyncio copies it into each update's task.
strict_media_mode: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "strict_media_mode", default=False
)


class MediaDownloadError(Exception):
    """Raised by ``download_media_with_retry`` once its spaced retries are spent
    on a *transient* Telegram file-serving failure.

    A filter re-raises it only under ``strict_media_mode`` (past_mode) so its
    retry wrapper re-runs from the checkpoint instead of committing a degraded
    mirror; the live mirror mirrors the original (un-watermarked / unrenamed)
    rather than lose the message. ``message_id`` is the source message
    past_mode uses to advance/skip its checkpoint — for an album this is
    overwritten to the album's last id so earlier siblings aren't stranded
    (see ``telemirror.past``'s ``process_album``). ``failed_message_id`` is always the
    specific message that actually could not be downloaded, for operator-
    facing reporting (e.g. the replay's "skipped a post" notice): ``message_id`` as
    raised, before any such overwrite.
    """

    def __init__(self, *args, message_id: Optional[int] = None) -> None:
        super().__init__(*args)
        self.message_id = message_id
        self.failed_message_id = message_id


class DiskSpaceError(MediaDownloadError):
    """No room for the file. ``full``: True — on the whole disk (`DISK_MIN_FREE`:
    past_mode waits for room, nothing would fit); False — only this one
    doesn't fit; None — there was, but the disk filled meanwhile (both are worth
    a few retries: room taken by other files comes back)."""

    def __init__(self, *args, message_id: Optional[int] = None, full: Optional[bool]) -> None:
        super().__init__(*args, message_id=message_id)
        self.full = full


class VideoCutError(MediaDownloadError):
    """A big video can't be cut into parts (its codec, its keyframes): a retry
    would download it for the same end. past_mode skips it and tells the admins."""


class CdnFileError(MediaDownloadError):
    """Telegram serves the file only from a CDN (``CdnRedirectError``): a retry
    ends the same. past_mode skips the post and tells the admins."""


class FileNotServedError(MediaDownloadError):
    """Telegram answered, but didn't give the file at any attempt. An open
    source's original still goes by reference: see ``reupload_errors``.
    Otherwise past_mode tries one more round an hour later, then skips the post."""


# Open sources' posts (an album is one) with a file Telegram didn't give, and
# since when: for a day its refusal of any of their files is taken at once —
# a round of attempts for the post, not for each file, filter and target.
_not_served: dict[tuple[int, int], float] = {}
_NOT_SERVED_TTL_SEC = 24 * 3600
# The last post with a file refused for a whole round, until Telegram gives any
# file: another post's refused meanwhile is an outage, not the file.
_refused_post: Optional[tuple[int, int]] = None


def _post_key(message: EventMessage) -> tuple[int, int]:
    return message.chat_id, getattr(message, "grouped_id", None) or message.id


def _is_open(message: EventMessage) -> bool:
    """The source is known to let its posts be copied by reference."""
    chat = getattr(message, "chat", None)
    return chat is not None and not getattr(chat, "noforwards", False) and not getattr(message, "noforwards", False)


def _remembered(message: EventMessage) -> bool:
    """In ``_not_served``, and not edited since (the file may be another one)."""
    refused_at = _not_served.get(_post_key(message))
    edited = getattr(message, "edit_date", None)
    return (
        refused_at is not None
        and time.time() - refused_at < _NOT_SERVED_TTL_SEC
        and not (edited and edited.timestamp() > refused_at)
    )


# The temp files being used, by path: what each will take on the disk in all.
_disk_taken: dict[str, int] = {}
# Until when a live post waits for a full disk, by its (chat, message): one wait
# for all its targets and filters. Emptied once there is room.
_disk_waits: dict[tuple[int, int], float] = {}


def _still_to_come() -> int:
    """Bytes the other temp files will yet take of the disk's free space."""
    return sum(
        max(0, need - (os.path.getsize(path) if os.path.exists(path) else 0))
        for path, need in _disk_taken.items()
    )


async def ensure_disk_space(message: EventMessage, need: int) -> None:
    """Returns once ``need`` bytes of temp files fit, next to the other ones in
    use — those are waited for, they go by themselves. Otherwise raises
    `DiskSpaceError`; on a full disk the live mirror first waits for room (the
    drip in it doesn't: ``strict_media_mode``, its replay waits)."""
    link = private_message_link(message.chat_id, message.id)
    warned = False
    while True:
        free = shutil.disk_usage(tempfile.gettempdir()).free
        full = free < DISK_MIN_FREE
        if not full and free - _still_to_come() - need >= DISK_MIN_FREE - UPLOAD_LIMIT_BYTES:
            _disk_waits.clear()
            return
        if not _disk_taken:
            if not full:
                raise DiskSpaceError(
                    f"{link}: not enough disk space ({need / 1e9:.1f} GB needed, {free / 1e9:.1f} GB free)",
                    message_id=message.id, full=False,
                )
            now = time.monotonic()
            until = _disk_waits.setdefault((message.chat_id, message.id), now + _LIVE_DISK_WAIT_SEC)
            if strict_media_mode.get() or now >= until:
                raise DiskSpaceError(
                    f"{link}: the disk is full ({free / 1e9:.1f} GB free)", message_id=message.id, full=True
                )
            if not warned:
                logger.warning("%s: the disk is full (%.1f GB free), waiting for room", link, free / 1e9)
                warned = True
        await asyncio.sleep(_DISK_POLL_SEC)


async def fetch_fresh_media(client, chat_id: int, ids):
    """Refetch source message(s) by id for a fresh ``.media`` (the one grabbed
    when a message was iterated can go stale before it's used). ``ids`` may be
    a single id or a list of ids; the return shape mirrors it — a single
    ``.media`` or a list of them, in the same order as ``ids``.

    Returns ``None`` if any target message is gone or has lost its media,
    leaving it to the caller to decide how to surface that (raise, log and
    skip, ...) — shared by `download_media_with_retry` below and
    `EventProcessor._send_with_reference_refresh` in mirroring.py, which differ
    only in that reaction.
    """
    fresh = await client.get_messages(chat_id, ids=ids)
    if not utils.is_list_like(ids):
        if fresh is None or not fresh.media:
            return None
        return fresh.media
    fresh_list = fresh if utils.is_list_like(fresh) else [fresh]
    if (
        not fresh_list
        or len(fresh_list) != len(ids)
        or any(item is None or not item.media for item in fresh_list)
    ):
        return None
    return [item.media for item in fresh_list]


async def download_media_with_retry(message: EventMessage, *, original_goes: bool = True, **kwargs):
    """``message._client.download_media(message=message, **kwargs)`` with spaced
    retries over transient Telegram file-serving errors.

    A Telegram DC hiccup makes ``GetFileRequest`` time out; Telethon's own ``_call``
    retries its server errors ~6× over ~12s and, with ``MirrorClient``,
    collapses them into ``ValueError('Request was unsuccessful N time(s), …')`` —
    the only ValueError worth a slow retry (``is_collapsed_server_error``), a bare
    one is a real bug. FloodWaitError is a deliberate omission: it must reach past_mode's retry
    wrapper. When the retries are spent the failure is re-raised as
    ``MediaDownloadError``; a non-transient error propagates unchanged.

    ``FileReferenceExpiredError`` (the file_reference grabbed when the message was
    iterated went stale before download) is handled separately, once: the message
    is refetched for a fresh reference and the download retried immediately, with
    no delay — it isn't a transient DC hiccup. A second occurrence after the
    refresh, or a refresh that finds the source gone, is re-raised as
    ``MediaDownloadError`` — same as an exhausted transient failure — so
    ``strict_media_mode`` callers still get the checkpoint-preserving retry
    contract instead of silently falling through to a bare ``except Exception``.
    If the post-refresh retry itself hits a transient error, it falls back to
    whatever is left of the normal spaced-retry schedule below rather than
    giving up.

    A file Telegram answered for at every attempt but didn't give raises
    ``FileNotServedError``, in an open source's post at the first refusal if the
    post is in ``_not_served``. Not when it's an outage (``_refused_post``), nor
    with ``original_goes=False`` (the original has the source's mark to remove):
    then it's a plain ``MediaDownloadError`` after a whole round.
    """
    global _refused_post
    attempts = len(_DOWNLOAD_RETRY_DELAYS) + 1
    remembered = original_goes and _remembered(message)
    only_refused = True
    refreshed = False
    i = 0
    while i < attempts:
        try:
            downloaded = await message._client.download_media(message=message, **kwargs)
            _refused_post = None
            return downloaded
        except errors.FileReferenceExpiredError as e:
            link = private_message_link(message.chat_id, message.id)
            if refreshed:
                raise MediaDownloadError(
                    f"{link}: file_reference expired again after refresh",
                    message_id=message.id,
                ) from e
            try:
                fresh_media = await fetch_fresh_media(
                    message._client, message.chat_id, message.id
                )
            except (ConnectionError, asyncio.TimeoutError, ValueError) as refetch_error:
                # A transient failure of the refetch itself: the same contract as
                # an exhausted download (strict mode retries the post later),
                # not a generic error a filter would quietly fall back on.
                if isinstance(refetch_error, ValueError) and not is_collapsed_server_error(refetch_error):
                    raise
                raise MediaDownloadError(
                    f"{link}: file_reference refresh failed ({refetch_error})",
                    message_id=message.id,
                ) from refetch_error
            if fresh_media is None:
                raise MediaDownloadError(
                    f"{link}: source message is gone, can't refresh file_reference",
                    message_id=message.id,
                ) from e
            # Mutate the caller's message in place (not `message = fresh`) so
            # the refreshed reference is visible to the caller too — mirroring.py
            # does the same for its own shared message/album objects, letting
            # a later fan-out target reuse this refresh instead of redoing it.
            message.media = fresh_media
            refreshed = True
            # Retry with the fresh reference at the same `i` — the refresh
            # itself doesn't spend a budgeted attempt. A transient failure on
            # this retry now falls into the ConnectionError/TimeoutError/
            # ValueError handler below and reuses the remaining schedule; a
            # second FileReferenceExpiredError re-enters this except block
            # with `refreshed` already True and raises, above.
            continue
        except CdnRedirectError as e:
            link = private_message_link(message.chat_id, message.id)
            raise CdnFileError(f"{link}: {e}", message_id=message.id) from e
        except (ConnectionError, asyncio.TimeoutError, ValueError) as e:
            transient = not isinstance(e, ValueError) or is_collapsed_server_error(e)
            if not transient:
                raise
            link = private_message_link(message.chat_id, message.id)
            refused = is_collapsed_server_error(e)
            only_refused = only_refused and refused
            if i == attempts - 1 or (remembered and refused):
                not_served = remembered and refused
                if not remembered and only_refused:
                    post = _post_key(message)
                    if _refused_post in (None, post):
                        _refused_post = post
                        not_served = original_goes
                        if _is_open(message):
                            _not_served[post] = time.time()
                raise (FileNotServedError if not_served else MediaDownloadError)(
                    f"{link}: download failed after {i + 1} attempts ({e})",
                    message_id=message.id,
                ) from e
            delay = _DOWNLOAD_RETRY_DELAYS[i]
            logger.warning(
                "media download failed (%s: %s) %s — retry %d/%d in %ds",
                type(e).__name__,
                e,
                link,
                i + 1,
                attempts - 1,
                delay,
            )
            await asyncio.sleep(delay)
            i += 1


def _is_part_refused(e: BaseException) -> bool:
    """Telegram answered False to a part of the upload: Telethon's bare RuntimeError."""
    return isinstance(e, RuntimeError) and str(e).startswith("Failed to upload file part")


def reupload_errors(
    fallback: Any,
    media_error_fmt: str,
    exception_fmt: str,
    log_arg=lambda message: message.chat_id,
    cdn_fallback: bool = True,
):
    """Decorator for a re-upload coroutine ``(self, message, *a, **kw) -> T``,
    applying the contract every re-uploading filter needs:

    - ``FloodWaitError``/``FloodPremiumWaitError`` always propagate — past_mode's
      retry wrapper must see them, not a swallowed fallback.
    - ``MediaDownloadError`` propagates too under ``strict_media_mode``
      (past_mode replay); otherwise it's logged via ``media_error_fmt %
      log_arg(message)`` and ``fallback`` is returned.
    - Any other exception is logged (with traceback) via ``exception_fmt %
      log_arg(message)`` and also returns ``fallback``.

    A file on a CDN (``CdnFileError``) can't be downloaded at all: ``fallback``
    under ``strict_media_mode`` too — the original is better than no post.
    ``cdn_fallback=False``: there is no original to send, it propagates.
    So for a file Telegram didn't give (``FileNotServedError``), if the source
    is open: a protected one's original can't be sent.

    ``fallback`` may be a plain value or a ``callable(message) -> T`` for a
    case that needs the message to build it (e.g. a distinct failure sentinel).
    ``log_arg`` defaults to the message's ``chat_id``; pass e.g.
    ``private_message_link`` when a site's existing log text needs the full link.
    """

    def decorator(fn):
        @wraps(fn)
        async def wrapper(self, message, *args, **kwargs):
            try:
                return await fn(self, message, *args, **kwargs)
            except FLOOD_ERRORS:
                raise
            except Exception as e:
                link = private_message_link(message.chat_id, message.id)
                if isinstance(e, OSError) and e.errno == errno.ENOSPC:
                    # filled meanwhile, by something else: not lost for that
                    e = DiskSpaceError(f"{link}: {e}", message_id=message.id, full=None)
                elif strict_media_mode.get() and (
                    isinstance(e, (ConnectionError, asyncio.TimeoutError))
                    or is_collapsed_server_error(e)
                    or (_is_part_refused(e) and not cdn_fallback)  # else the original goes
                ):
                    # the upload's network or server trouble: as the download's
                    e = MediaDownloadError(f"{link}: upload failed ({e})", message_id=message.id)
                if isinstance(e, MediaDownloadError):
                    original_goes = isinstance(e, CdnFileError) or (
                        isinstance(e, FileNotServedError) and _is_open(message)
                    )
                    if strict_media_mode.get() and not (cdn_fallback and original_goes):
                        raise e  # past_mode: keep the checkpoint put and retry the message
                    logger.warning(f"{media_error_fmt}: %s", log_arg(message), e)
                    return fallback(message) if callable(fallback) else fallback
                logger.exception(exception_fmt, log_arg(message))
                return fallback(message) if callable(fallback) else fallback

        return wrapper

    return decorator


class ReuploadCache:
    """TTL + LRU cache of re-uploaded media, keyed by the source media id.

    A filter that downloads+re-uploads media runs once per fan-out target
    (`mirroring.py` copies the message and re-runs the whole chain for each
    target). Caching the produced handle lets the same upload be re-sent to all
    targets instead of re-downloading N times. One instance is created per
    filter *instantiation* in `config.build_filters`, which in practice is
    process-wide whenever directions share the top-level `default_filters`
    (true for every currently deployed config) — only a direction with its
    own YAML `filters:` override gets an isolated instance, shared across
    all of that direction's source/target pairs. A shared instance
    means a burst of more than `size` distinct media items across unrelated
    source channels within the TTL window can evict each other's entries.
    Instances live for the process either way.
    """

    def __init__(self, size: int = 256, ttl: float = 600.0) -> None:
        self._size = size
        self._ttl = ttl
        self._data: OrderedDict[int, tuple[float, Any]] = OrderedDict()
        # keyed by (key, strict_media_mode): see get_or_create
        self._inflight: dict[tuple[int, bool], "asyncio.Future"] = {}

    def get(self, key: int) -> Optional[Any]:
        entry = self._data.get(key)
        if entry is None:
            return None
        cached_at, value = entry
        if time.monotonic() - cached_at > self._ttl:
            del self._data[key]
            return None
        self._data.move_to_end(key)
        return value

    def put(self, key: int, value: Any) -> None:
        self._data[key] = (time.monotonic(), value)
        self._data.move_to_end(key)
        while len(self._data) > self._size:
            self._data.popitem(last=False)

    async def get_or_create(
        self,
        key: int,
        factory: Callable[[], Awaitable[Any]],
        cacheable: Callable[[Any], bool] = lambda v: v is not None,
    ) -> Any:
        """Return the cached value for `key`, or run `factory()` once and
        cache its result. Concurrent callers for the same key (e.g. two
        Telegram updates dispatched as separate tasks that both process the
        same source media through a shared filter instance) await the same
        in-flight call instead of each redundantly downloading/re-encoding/
        re-uploading it. An exception from `factory()` propagates to every
        concurrent awaiter, matching each one's own expectation had it run
        alone (e.g. FloodWaitError must still reach past_mode's retry
        wrapper). `cacheable` decides whether a given result is worth
        caching — defaults to "not None" (a filter's own fallback value on
        failure is never cached, so the next attempt retries rather than
        being stuck with a remembered failure). It's evaluated exactly once,
        by whichever caller's `_run()` created the in-flight entry for this
        key — a caller that instead finds an existing `inflight` and just
        awaits it never gets its own `cacheable` argument consulted. Every
        caller sharing a given key must therefore agree on the caching
        policy for it (true today: each `@cached_reupload`-decorated method
        passes one fixed `cacheable` for the lifetime of its own `self._cache`
        instance) — this cache is not a fit for two call sites disagreeing on
        whether the same key's result is worth caching.

        Awaiting is shielded from the calling task's own cancellation: an
        awaiter being cancelled must not cancel `factory()` out from under
        any *other* concurrent awaiter of the same key. Cleanup of
        `_inflight[flight]` happens once, via a done-callback on the shared
        task itself, rather than in each awaiter's own `finally` — so it
        can't race a still-waiting sibling either.

        A caller under ``strict_media_mode`` (the drip, in the live mirror's
        process, on the same filter instances) never awaits the other mode's
        in-flight call, or the reverse: a failed download comes out of
        ``@reupload_errors`` inside ``factory()`` raised or as its fallback by
        the mode of whoever started it. A finished result is shared all the same.
        """
        cached = self.get(key)
        if cached is not None:
            return cached
        flight = (key, strict_media_mode.get())
        inflight = self._inflight.get(flight)
        if inflight is None:

            async def _run() -> Any:
                result = await factory()
                if cacheable(result):
                    self.put(key, result)
                return result

            inflight = asyncio.ensure_future(_run())
            self._inflight[flight] = inflight

            def _cleanup(task: "asyncio.Future") -> None:
                if self._inflight.get(flight) is inflight:
                    del self._inflight[flight]
                # Retrieved here: when every awaiter was cancelled, nobody else
                # reads a failure (asyncio would log "never retrieved").
                if not task.cancelled():
                    task.exception()

            inflight.add_done_callback(_cleanup)
        return await asyncio.shield(inflight)


def source_media_id(media: Optional["types.TypeMessageMedia"]) -> Optional[int]:
    """Stable id of the source photo/document, for `ReuploadCache` keys."""
    if isinstance(media, types.MessageMediaPhoto) and isinstance(
        media.photo, types.Photo
    ):
        return media.photo.id
    if isinstance(media, types.MessageMediaDocument) and isinstance(
        media.document, types.Document
    ):
        return media.document.id
    return None


def cached_media_result(
    cache: "ReuploadCache", message: EventMessage
) -> Optional["FilterResult[EventMessage]"]:
    """Applies a cached re-upload to `message.media` and returns the
    `FilterResult` a filter's `_process_message` should return immediately,
    or `None` if there's nothing cached yet for this media's source id — the
    caller should fall through to its own pre-check work in that case. Lets a
    filter's `_process_message` short-circuit before its own pre-check work
    (rename, size checks, attribute scans) on a fan-out target whose media a
    prior target already cached — `@cached_reupload`'s own single-flight
    cache alone only skips the expensive re-upload itself, not that up-front
    work. Shared by the re-uploading filters (`WatermarkRemovalFilter`,
    `DocumentFilenameFilter`) so this
    short-circuit is written once instead of identically copy-pasted into
    each `_process_message`.
    """
    key = source_media_id(message.media)
    if key is None:
        return None
    cached = cache.get(key)
    if cached is None:
        return None
    message.media = cached
    return FilterResult(FilterAction.CONTINUE, message)


def cached_reupload(
    cacheable: Callable[[Any], bool] = lambda v: v is not None,
):
    """Decorator for a re-upload coroutine ``(self, message, *a, **kw) -> T``:
    single-flighted and cached by ``source_media_id(message.media)`` via
    ``self._cache`` (a `ReuploadCache`). Stack it *outside*
    ``@reupload_errors`` (applied first / listed last) so a propagating
    FloodWaitError still reaches every concurrent awaiter, and a swallowed
    failure's fallback value is never cached (see ``cacheable``).
    """

    def decorator(fn):
        @wraps(fn)
        async def wrapper(self, message, *args, **kwargs):
            key = source_media_id(message.media)
            if key is None:
                return await fn(self, message, *args, **kwargs)
            cache: ReuploadCache = self._cache
            return await cache.get_or_create(
                key, lambda: fn(self, message, *args, **kwargs), cacheable
            )

        return wrapper

    return decorator


def filename_of(document: types.Document) -> Optional[str]:
    """Return the ``DocumentAttributeFilename`` value, or ``None``."""
    return next(
        (
            a.file_name
            for a in document.attributes
            if isinstance(a, types.DocumentAttributeFilename)
        ),
        None,
    )


@contextmanager
def temp_path(suffix: str = ""):
    """Yield a fresh temp file's path, always clean up."""
    with tempfile.NamedTemporaryFile(prefix="telemirror-tmp-", suffix=suffix, delete=False) as f:
        path = f.name
    try:
        yield path
    finally:
        if os.path.exists(path):
            os.unlink(path)


@asynccontextmanager
async def downloaded_tempfile(
    message: EventMessage, suffix: str = "", copies: int = 1, original_goes: bool = True
):
    """Download ``message``'s media to a temp file, yield its path, always clean up.
    ``copies``: how many times its size the caller takes on the disk.
    ``original_goes``: see `download_media_with_retry`."""
    size = getattr(getattr(getattr(message, "media", None), "document", None), "size", 0)
    if size:
        await ensure_disk_space(message, size * copies)
    with temp_path(suffix) as tmp_path:
        _disk_taken[tmp_path] = size * copies
        try:
            await download_media_with_retry(message, original_goes=original_goes, file=tmp_path)
            yield tmp_path
        finally:
            del _disk_taken[tmp_path]
