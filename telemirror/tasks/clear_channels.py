"""
Deletes every message in every recipient channel and supergroup topic
described in the config (CHAT_MAPPING).

Usage:
    python -m telemirror.tasks.clear_channels           # with confirmation
    python -m telemirror.tasks.clear_channels --dry-run # only shows the targets
    python -m telemirror.tasks.clear_channels --yes     # no prompt (the panel's task unit)
"""

import logging
import time
from typing import Dict, Optional, Set

from telethon import TelegramClient
from telethon.tl.functions.channels import DeleteHistoryRequest

from telemirror.account import open_account
from telemirror.config import (
    BROADCAST_CHANNEL,
    CHAT_MAPPING,
    DB_URL,
    LOG_LEVEL,
)
from telemirror.misc.topics import topic_id_of
from telemirror.storage import PostgresDatabase
from telemirror.tasks._common import confirm, run_task, safe_call

DELETE_BATCH = 100


def collect_targets(chat_mapping) -> Dict[int, Set[Optional[int]]]:
    """Collects {channel_id: set(topic_ids)} from CHAT_MAPPING's target channels."""
    targets: Dict[int, Set[Optional[int]]] = {}
    for tgt_map in chat_mapping.values():
        for tgt_id, cfgs in tgt_map.items():
            for cfg in cfgs:
                targets.setdefault(tgt_id, set()).add(cfg.to_topic_id)
    return targets


def channels_for_full_clear(targets: Dict[int, Set[Optional[int]]]) -> list:
    """Channels with no topic scoping — only these can be cleared wholesale
    via DeleteHistory."""
    return [channel_id for channel_id, topic_ids in targets.items() if None in topic_ids]


async def purge(
    client: TelegramClient,
    channel_id: int,
    topic_ids: Set[int],
    dry_run: bool,
    logger: logging.Logger,
) -> int:
    """Deletes messages from the given topics of a channel in a single history pass.

    Used to be called once per topic — K full passes over the channel's
    history; now a single pass routes messages to the topics that matter.
    """
    label = f"{channel_id} topics {sorted(topic_ids)}"
    deleted = 0
    batch: list = []

    async def flush():
        nonlocal deleted
        if not batch:
            return
        if not dry_run:
            done = await safe_call(
                client,
                lambda ids=list(batch): client.delete_messages(channel_id, ids),
            )
            if done is None:  # access lost: nothing deleted — not a cleared channel
                raise RuntimeError(f"no access to {channel_id}, messages not deleted")
        deleted += len(batch)
        batch.clear()

    async for msg in client.iter_messages(channel_id):
        if msg.action is not None:  # MessageService (channel created, pin, etc.) — skip
            continue
        if topic_id_of(msg) not in topic_ids:
            continue
        batch.append(msg.id)
        if len(batch) >= DELETE_BATCH:
            await flush()

    await flush()

    action = "Found (dry-run)" if dry_run else "Deleted"
    logger.info(f"[{label}] {action}: {deleted} message(s)")
    return deleted


async def _reset_db_state(
    cleared_targets: Dict[int, Set[Optional[int]]],
    dry_run: bool,
    logger: logging.Logger,
) -> None:
    """Resets past_mode checkpoints, binding_id rows and the dedup memory
    (post_fingerprint: their copies are gone, nothing there to repeat) of this
    project's sources for the cleared target channels — and the broadcast
    channel's `broadcast_sync` state when any of them is a broadcast target, or
    the next startup sync would treat every admin post as already delivered and
    never send it back."""
    pairs = [
        (src, tgt)
        for src, tgt_map in CHAT_MAPPING.items()
        for tgt in tgt_map
        if tgt in cleared_targets
    ]
    target_ids = list(cleared_targets)
    bc = BROADCAST_CHANNEL
    reset_broadcast = bc is not None and any(
        tgt in cleared_targets for tgt in CHAT_MAPPING.get(bc, {})
    )

    if dry_run:
        logger.info(
            f"(dry-run) Would reset {len(pairs)} checkpoint(s) and clear "
            f"binding_id and post_fingerprint for {len(target_ids)} channel(s)"
            + (f", and broadcast_sync for {bc}" if reset_broadcast else "")
        )
        return

    if DB_URL is None:  # USE_MEMORY_DB
        return  # in-memory state doesn't survive a restart

    db = await PostgresDatabase(connection_string=DB_URL)
    try:
        for src, tgt in pairs:
            await db.delete_past_mode_checkpoint(src, tgt)
            logger.info(f"[checkpoint] reset: {src}→{tgt}")
        for tgt in target_ids:
            await db.delete_bindings_for_mirror(tgt)
            logger.info(f"[binding_id] cleared: {tgt}")
        sources = sorted({src for src, _tgt in pairs})
        if sources:
            await db.prune_fingerprints(int(time.time()) + 1, sources, target_ids)
            logger.info(f"[post_fingerprint] cleared: {len(target_ids)} channel(s)")
        if reset_broadcast and bc is not None:
            # Every post is re-run through new_message on the next start; its
            # per-target dedup re-sends only to the targets cleared here.
            synced = await db.get_broadcast_sync(bc)
            await db.delete_broadcast_sync(bc, list(synced))
            logger.info(f"[broadcast_sync] reset: {bc}")
    finally:
        await db.close()


async def _run(logger: logging.Logger, dry_run: bool, assume_yes: bool = False) -> None:
    targets = collect_targets(CHAT_MAPPING)
    if not targets:
        logger.warning("CHAT_MAPPING is empty — nothing to clear.")
        return

    # Channels without topic scoping are cleared wholesale via DeleteHistory —
    # their history isn't scanned. The rest get one pass per channel over
    # their set of topics.
    full_clear = set(channels_for_full_clear(targets))
    topic_only = {
        channel_id: {t for t in topic_ids if t is not None}
        for channel_id, topic_ids in targets.items()
        if channel_id not in full_clear
    }

    logger.info(
        f"Targets: {len(topic_only)} topic-scoped + {len(full_clear)} full clear"
    )
    for channel_id, tids in topic_only.items():
        logger.info(f"  {channel_id} topics {sorted(tids)}")
    for channel_id in full_clear:
        logger.info(f"  {channel_id} (DeleteHistory)")

    if not dry_run and not assume_yes:
        if not confirm("Proceed with deletion?"):
            logger.info("Cancelled.")
            return

    total = 0
    # Only channels that were actually cleared (or would be, in dry-run) get
    # their DB state reset — a channel whose purge/DeleteHistory call failed
    # must keep its checkpoint, or a later past_mode/live run would think it's
    # starting clean and re-mirror everything into a channel that still has
    # the old (un-deleted) messages, duplicating content.
    cleared: Dict[int, Set[Optional[int]]] = {}
    async with open_account(logger, flood_sleep_threshold=60) as (client, _me):
        for channel_id, tids in topic_only.items():
            try:
                total += await purge(client, channel_id, tids, dry_run, logger)
                cleared[channel_id] = targets[channel_id]
            except Exception as e:
                logger.error(f"[{channel_id}] Error: {e}")

        if dry_run:
            logger.info(
                f"(dry-run) DeleteHistory would be called for {len(full_clear)} channel(s)"
            )
            cleared.update({channel_id: targets[channel_id] for channel_id in full_clear})
        else:
            for channel_id in full_clear:
                try:
                    await client(DeleteHistoryRequest(
                        channel=channel_id, max_id=0, for_everyone=True
                    ))
                    logger.info(f"[{channel_id}] DeleteHistory done")
                    cleared[channel_id] = targets[channel_id]
                except Exception as e:
                    logger.error(f"[{channel_id}] DeleteHistory error: {e}")

        await _reset_db_state(cleared, dry_run, logger)

    action = "Found (dry-run)" if dry_run else "Total deleted"
    logger.info(f"{action}: {total} message(s) (topic-scoped channels).")


def main() -> None:
    run_task("clear_channels", "Clear telemirror's recipient channels", _run, LOG_LEVEL,
             dry_run_help="Only show what would be deleted, without deleting anything")


if __name__ == "__main__":
    main()
