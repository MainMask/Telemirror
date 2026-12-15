import asyncio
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
from ._media import (
    UPLOAD_LIMIT_BYTES,
    CdnFileError,
    ReuploadCache,
    VideoCutError,
    cached_media_result,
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
    of it tracked as the post's copy (``EventProcessor._send_message_to``).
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

    async def _process_album(
        self, album: EventAlbumMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventAlbumMessage]:
        # also a rich post's media, under its NewMessage: no item of it can be cut either
        return await super()._process_album(album, events.Album.Event)

    async def _process_message(
        self, message: EventMessage, event_type: Type[EventLike]
    ) -> FilterResult[EventMessage]:
        if not (message.chat and message.chat.noforwards and message.media):
            return FilterResult(FilterAction.CONTINUE, message)

        key = source_media_id(message.media)
        if (
            key is not None
            and isinstance(self._cache.get(key), list)
            and not self._can_split(message, message.media.document, event_type)
        ):
            # cut for a post of its own a moment ago — no use here: see _can_split
            return FilterResult(FilterAction.DISCARD, message)
        result = cached_media_result(self._cache, message)
        if result is not None:
            return result

        if isinstance(message.media, types.MessageMediaDocument):
            doc = message.media.document
            if not isinstance(doc, types.Document):
                return FilterResult(FilterAction.DISCARD, message)

        new_media = await self._reupload(message, event_type)
        if isinstance(new_media, list) and not self._can_split(message, message.media.document, event_type):
            # awaited the post's own upload (an edit meanwhile): as above
            return FilterResult(FilterAction.DISCARD, message)
        if new_media is _REUPLOAD_FAILED:
            # live: protected media is unusable without a successful reupload
            # — there is nothing to mirror, so drop it (already logged).
            return FilterResult(FilterAction.DISCARD, message)

        if new_media is not None:
            message.media = new_media

        return FilterResult(FilterAction.CONTINUE, message)

    @cached_reupload(cacheable=lambda v: v is not None and v is not _REUPLOAD_FAILED)
    @reupload_errors(
        fallback=_REUPLOAD_FAILED,
        media_error_fmt=(
            "RestrictSavingContentBypassFilter: download failed, cannot bypass "
            "protection (chat_id=%s) — discarding"
        ),
        exception_fmt="RestrictSavingContentBypassFilter: bypass failed (chat_id=%s)",
        cdn_fallback=False,
    )
    async def _reupload(self, message: EventMessage, event_type: Type[EventLike]):
        if isinstance(message.media, types.MessageMediaPhoto):
            return await self._process_photo(message)
        if isinstance(message.media, types.MessageMediaDocument):
            return await self._process_document(message, event_type)
        return None

    async def _process_photo(self, message: EventMessage):
        photo_bytes: bytes = await download_media_with_retry(message, file=bytes)
        return await message._client.upload_file(photo_bytes, file_name="photo.jpg")

    async def _process_document(self, message: EventMessage, event_type: Type[EventLike]):
        doc = message.media.document
        if doc.size > UPLOAD_LIMIT_BYTES and not (await message._client.get_me()).premium:
            if not self._can_split(message, doc, event_type):
                logger.info(
                    "RestrictSavingContentBypassFilter: skipping %.2f GB file (chat_id=%s) — "
                    "exceeds the ~2GB upload limit for accounts without Telegram Premium",
                    doc.size / 1024**3,
                    message.chat_id,
                )
                return _REUPLOAD_FAILED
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
    def _can_split(
        message: EventMessage, doc: types.Document, event_type: Type[EventLike]
    ) -> bool:
        """A new post's only video: an album's item can't become several, and
        an edit replaces one message's media."""
        return (
            event_type is events.NewMessage.Event
            and not message.grouped_id
            and any(isinstance(a, types.DocumentAttributeVideo) for a in doc.attributes)
        )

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
