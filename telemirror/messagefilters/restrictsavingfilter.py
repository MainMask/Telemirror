import asyncio
import copy
import logging
import mimetypes
import os
import subprocess
import tempfile
from typing import List, Optional, Set, Type

from telethon import errors, events, utils
from telethon.tl import functions, types

from ..hints import EventAlbumMessage, EventLike, EventMessage
from ..misc.links import private_message_link
from ..misc.telegram_client import FLOOD_ERRORS
from ..misc.videosplit import async_split_video
from ..outcomes import current as current_outcomes
from ..richmessage import ALBUM_LIMIT
from ._media import (
    UPLOAD_LIMIT_BYTES,
    CdnFileError,
    ReuploadCache,
    VideoCutError,
    cached_reupload,
    download_media_with_retry,
    downloaded_tempfile,
    ensure_disk_space,
    filename_of,
    reupload_errors,
    source_media_id,
)
from .base import FilterAction, FilterResult, MessageFilter

logger = logging.getLogger(__name__)

# Distinct from `None` (= "no processing needed for this media kind, pass
# through unchanged") so `_process_message` can tell a real reupload failure
# apart from a legitimately unhandled media kind and DISCARD only the former.
_REUPLOAD_FAILED = object()
# A file over the upload limit that can't be cut: see `_without_file`.
_TOO_BIG = object()

# Big videos are cut one at a time, process-wide: each takes twice its size on
# the disk, and several at once would each count on the same free space.
_big_videos = asyncio.Semaphore(1)


class RestrictSavingContentBypassFilter(MessageFilter):
    """Bypasses Telegram's `restrict saving content` (noforwards) protection.

    Downloads media from a protected source message and re-uploads it as a
    fresh file, so the outgoing message no longer references the protected
    origin. Non-file media (polls, geo, contacts, webpages, ...) isn't
    subject to this restriction and is passed through unchanged.

    A video over the upload limit of an account without Telegram Premium is cut
    into parts: ``media`` becomes their list, sent as one album, every message
    of it tracked as the post's copy (``EventProcessor._send_message_to``; a
    rich post's video — ``_put_rich_media``; an album's — its items there, while
    the album has room). Another file over it is left out: the post goes without
    it, with a note after its text.
    """

    mutates_content = True
    consumes_media = True

    def __init__(self) -> None:
        # Re-send one re-upload to all fan-out targets (keyed by source id).
        self._cache = ReuploadCache()
        # Big videos that can't be cut: not downloaded again for the next target.
        self._uncuttable: Set[int] = set()

    @property
    def restricted_content_allowed(self) -> bool:
        return True

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike], room: int = 0
    ) -> FilterResult[EventMessage]:
        """`room`: how many more items its album can take (a big video's parts)."""
        if not (message.chat and message.chat.noforwards and message.media):
            return FilterResult(FilterAction.CONTINUE, message)

        key = source_media_id(message.media)
        new_media = self._cache.get(key) if key is not None else None
        if new_media is None:
            if isinstance(message.media, types.MessageMediaDocument) and not isinstance(
                message.media.document, types.Document
            ):
                return FilterResult(FilterAction.DISCARD, message)
            new_media = await self._reupload(message, event_type, room)
        if new_media is _REUPLOAD_FAILED:
            # live: protected media is unusable without a successful reupload
            # — there is nothing to mirror, so drop it (already logged).
            return FilterResult(FilterAction.DISCARD, message)
        if new_media is _TOO_BIG or (
            # cut for another post, or into more parts than expected: see _takes_parts
            isinstance(new_media, list) and not self._takes_parts(message, len(new_media), event_type, room)
        ):
            return self._without_file(message, event_type)

        if new_media is not None:
            message.media = new_media

        return FilterResult(FilterAction.CONTINUE, message)

    def _without_file(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        """A file over the upload limit that can't be cut: a new post goes
        without it, with a note after its text; an edit is skipped."""
        doc = message.media.document
        if event_type is events.MessageEdited.Event:
            logger.info(
                "RestrictSavingContentBypassFilter: skipping %.2f GB file (chat_id=%s) — "
                "exceeds the ~2GB upload limit for accounts without Telegram Premium",
                doc.size / 1024**3,
                message.chat_id,
            )
            return FilterResult(FilterAction.DISCARD, message)
        size = f"{doc.size / 1024**3:.1f}".replace(".", ",")
        message.media = None
        self._add_text(message, (
            f"📎 Видео ({size} ГБ) не удалось перенести: оно слишком большое." if self._is_video(doc)
            else f"📎 Файл ({size} ГБ) не удалось перенести: он слишком большой."
        ), [])
        if (outcomes := current_outcomes.get()) is not None:
            outcomes.noted.add(message.id)
        return FilterResult(FilterAction.CONTINUE, message)

    async def _process_album(
        self, album: EventAlbumMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventAlbumMessage]:
        """A big video's parts take its place in the album, the first with its
        text. An item whose file is too big leaves the album (all of them: one
        stays, the text alone), its text with the note goes to another's. A rich
        post's (`EventProcessor._filter`) stays, without media: the note is the post's."""
        left_out = []
        room = ALBUM_LIMIT - len(album)
        for idx, message in enumerate(album):
            had_media = message.media is not None
            action, album[idx] = await self._process_message(message, event_type, room)
            if action is not FilterAction.CONTINUE:
                return FilterResult(action, album)
            if had_media and message.media is None:
                left_out.append(message)
                room += 1
            elif isinstance(message.media, list):
                room -= len(message.media) - 1
        is_album = event_type is events.Album.Event
        if left_out:
            if is_album:
                album = [m for m in album if m.media is not None] or album[:1]
            to = next((m for m in album if m.message), album[0]) if is_album else album[0]
            for m in left_out:
                if m is not to:
                    self._add_text(to, m.message, m.entities or [])
            if (outcomes := current_outcomes.get()) is not None:
                outcomes.noted = {to.id}
        if is_album:
            album = [item for m in album for item in self._items(m)]
        return FilterResult(FilterAction.CONTINUE, album)

    @staticmethod
    def _items(message: EventMessage) -> List[EventMessage]:
        """The album's items it becomes: a cut video's — one a part, all of its id."""
        if not isinstance(message.media, list):
            return [message]
        items = [copy.copy(message) for _ in message.media]
        for item, part in zip(items, message.media, strict=True):
            item.media = part
        for item in items[1:]:
            item.message, item.entities = "", None
        return items

    @staticmethod
    def _add_text(message: EventMessage, text: str, entities: List[types.TypeMessageEntity]) -> None:
        """`text` after the message's own, apart by an empty line."""
        before = f"{message.message}\n\n" if message.message else ""
        moved = [copy.copy(e) for e in entities]
        for e in moved:
            e.offset += len(utils.add_surrogate(before))
        message.message, message.entities = before + text, [*(message.entities or []), *moved]

    @cached_reupload(cacheable=lambda v: v is not None and v is not _REUPLOAD_FAILED and v is not _TOO_BIG)
    @reupload_errors(
        fallback=_REUPLOAD_FAILED,
        media_error_fmt=(
            "RestrictSavingContentBypassFilter: download failed, cannot bypass "
            "protection (chat_id=%s) — discarding"
        ),
        exception_fmt="RestrictSavingContentBypassFilter: bypass failed (chat_id=%s)",
        cdn_fallback=False,
    )
    async def _reupload(self, message: EventMessage, event_type: Type[EventLike], room: int):
        if isinstance(message.media, types.MessageMediaPhoto):
            return await self._process_photo(message)
        if isinstance(message.media, types.MessageMediaDocument):
            return await self._process_document(message, event_type, room)
        return None

    async def _process_photo(self, message: EventMessage):
        photo_bytes: bytes = await download_media_with_retry(message, file=bytes)
        return await message._client.upload_file(photo_bytes, file_name="photo.jpg")

    async def _process_document(self, message: EventMessage, event_type: Type[EventLike], room: int):
        doc = message.media.document
        if doc.size > UPLOAD_LIMIT_BYTES and not (await message._client.get_me()).premium:
            at_least = -(-doc.size // UPLOAD_LIMIT_BYTES)  # not downloaded for parts that won't fit
            if not (self._is_video(doc) and self._takes_parts(message, at_least, event_type, room)):
                return _TOO_BIG
            return await self._process_big_video(message, doc)
        filename = filename_of(doc)
        suffix = (
            os.path.splitext(filename)[1]
            if filename
            else (mimetypes.guess_extension(doc.mime_type) or "")
        )

        try:
            async with downloaded_tempfile(message, suffix=suffix) as tmp_path:
                handle = await message._client.upload_file(
                    tmp_path, file_name=filename or os.path.basename(tmp_path)
                )
        except CdnFileError:
            sticker = await self._sticker_from_set(message._client, doc)
            if sticker is None:
                raise
            return sticker
        return types.InputMediaUploadedDocument(
            file=handle, mime_type=doc.mime_type, attributes=doc.attributes
        )

    @staticmethod
    async def _sticker_from_set(client, doc: types.Document) -> Optional[types.InputMediaDocument]:
        """The same sticker as its set gives it: sent without a download, the
        protected chat isn't its origin. None: not a sticker, or not in a set."""
        sticker = next((a for a in doc.attributes if isinstance(a, types.DocumentAttributeSticker)), None)
        if sticker is None or isinstance(sticker.stickerset, types.InputStickerSetEmpty):
            return None
        try:
            found = await client(functions.messages.GetStickerSetRequest(stickerset=sticker.stickerset, hash=0))
        except FLOOD_ERRORS:
            raise
        except errors.RPCError:  # the set is gone, or not given to us
            return None
        return next((utils.get_input_media(d) for d in found.documents if d.id == doc.id), None)

    @staticmethod
    def _is_video(doc: types.Document) -> bool:
        return any(isinstance(a, types.DocumentAttributeVideo) for a in doc.attributes)

    @staticmethod
    def _takes_parts(message: EventMessage, count: int, event_type: Type[EventLike], room: int) -> bool:
        """A new post's only video, or a rich post's (sent as a regular one
        without Premium), can be `count` parts; an album's — while it has room
        for them; an edit replaces one message's media."""
        if event_type is events.Album.Event:
            return count - 1 <= room
        return event_type is events.NewMessage.Event and not message.grouped_id

    async def _process_big_video(
        self, message: EventMessage, doc: types.Document
    ) -> List[types.InputMediaUploadedDocument]:
        """The video's parts, uploaded, in order."""
        stem = os.path.splitext(filename_of(doc) or "video")[0]
        video = next(a for a in doc.attributes if isinstance(a, types.DocumentAttributeVideo))
        link = private_message_link(message.chat_id, message.id)
        if doc.id in self._uncuttable:
            raise VideoCutError(f"{link}: can't cut the video (tried already)", message_id=message.id)
        uploaded = []
        await ensure_disk_space(message, 0)  # a full disk is waited out beside the others, not in turn
        async with _big_videos:
            with tempfile.TemporaryDirectory(prefix="telemirror-tmp-") as out_dir:
                async with downloaded_tempfile(message, suffix=".mp4", copies=2) as tmp_path:
                    try:
                        parts = await async_split_video(tmp_path, out_dir, UPLOAD_LIMIT_BYTES)
                    except (RuntimeError, ValueError, FileNotFoundError, subprocess.SubprocessError) as e:
                        self._uncuttable.add(doc.id)
                        raise VideoCutError(
                            f"{link}: can't cut the video: {e}", message_id=message.id
                        ) from e
                logger.info(
                    "RestrictSavingContentBypassFilter: %.2f GB video (chat_id=%s) cut into %d parts",
                    doc.size / 1024**3,
                    message.chat_id,
                    len(parts),
                )
                for number, part in enumerate(parts, start=1):
                    name = f"{stem}_{number}.mp4"
                    uploaded.append(types.InputMediaUploadedDocument(
                        file=await message._client.upload_file(str(part.path), file_name=name),
                        mime_type="video/mp4",
                        nosound_video=True,  # a short silent part would become a GIF
                        attributes=[
                            types.DocumentAttributeVideo(
                                duration=part.duration, w=video.w, h=video.h, supports_streaming=True
                            ),
                            types.DocumentAttributeFilename(name),
                        ],
                    ))
        return uploaded
