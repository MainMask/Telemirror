"""The live mirror: ``python -m telemirror.live`` (``telemirror@<key>.service``).

Projects on one session file run in one process — one connection per
session (``telemirror.misc.session_lock``): the mirror that takes the
session's lock hosts every project on it that is turned on (its mirror in
``projects/autostart.list``); the others' processes wait for the lock — a
host that stops hands over to one of them."""

import asyncio
import atexit
import functools
import logging
import os
import runpy
import sys
import threading
import time
import warnings
from typing import TYPE_CHECKING, Any, Callable, Coroutine, List, Optional, Sequence, Tuple

from aiohttp import web

from telemirror import projects
from telemirror.misc import sdnotify
from telemirror.mirroring import Mirroring
from telemirror.misc.telegram_client import build_telegram_client
from telemirror.notify import BotNotifier
from telemirror.misc.log_setup import setup_stdout_logger
from telemirror.misc.session_lock import SessionBusy, lock_session
from telemirror.misc.signals import cancel_on_sigterm
from telemirror.sink import LiveSink
from telemirror.storage import open_database

# A project hosted by another's mirror: (key, chat mapping, broadcast channel)
if TYPE_CHECKING:  # not at run time: telemirror.past reads this process's config on import
    from telemirror.past import AccountPace

Hosted = Tuple[str, dict, Optional[int]]

# How often a mirror waiting for its session tries the lock again.
WAIT_TURN_SEC = 5
# How long a stopping process waits for a notice still being sent (``_not_mirrored``).
NOTICE_EXIT_WAIT_SEC = 5


async def serve_health_endpoint(host: str, port: int) -> web.AppRunner:
    """Answer 204 at ``/`` — systemd's health check (``telemirror.health``)
    polls it. Returns the runner to clean up on exit."""

    async def health(_):
        return web.Response(status=204)

    app = web.Application()
    app.add_routes([web.get("/", health)])
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    return runner


async def run_telemirror(
    db_url: Optional[str],
    api_id: str,
    api_hash: str,
    api_device_model: Optional[str],
    api_system_version: Optional[str],
    api_app_version: Optional[str],
    session_string: str,
    chat_mapping: dict,
    logger: logging.Logger,
    host: str,
    port: int,
    broadcast_channel: Optional[int] = None,
    api_lang_pack: Optional[str] = None,
    api_system_lang_code: Optional[str] = None,
    project_key: Optional[str] = None,
    history: Optional[Callable[..., Coroutine[Any, Any, None]]] = None,
    others: Sequence[Hosted] = (),
    log_level: str = "INFO",
    account: Optional["AccountPace"] = None,
):
    """``history`` (``telemirror.past.drip_history``, when a direction has a
    drip): ``(client, database, logger, processor)``, run beside the mirror.
    ``others``: the projects on this session hosted here too (``hosted``).
    ``account``: the pace their drips share with ``history`` (``AccountPace``)."""
    # return_exceptions=True: with the default False, gather() propagates the
    # first exception without cancelling the other awaitable, which keeps
    # running in the background — if the DB side succeeds after the health
    # side already raised, the opened connection pool would never be
    # assigned anywhere and so never closed. Handle both outcomes ourselves
    # so whatever opened is always closed before we re-raise.
    health_result, db_result = await asyncio.gather(
        serve_health_endpoint(host=host, port=port), open_database(db_url, logger),
        return_exceptions=True,
    )
    if isinstance(db_result, BaseException):
        if isinstance(health_result, BaseException):
            logger.error(health_result, exc_info=health_result)
        else:
            await health_result.cleanup()
        raise db_result
    database = db_result
    if isinstance(health_result, BaseException):
        await database.close()
        raise health_result
    runner = health_result

    try:
        notifier = BotNotifier.from_env(project_key, "live")
        # connection_retries=1000 keeps auto-reconnecting through a long outage
        # instead of exiting; the watchdog (Mirroring.WATCHDOG_DISCONNECT_GRACE_SEC)
        # is what bounds how long we wait before a fresh-process restart.
        client = build_telegram_client(
            session_string,
            api_id,
            api_hash,
            device_model=api_device_model,
            system_version=api_system_version,
            app_version=api_app_version,
            lang_pack=api_lang_pack,
            system_lang_code=api_system_lang_code,
            connection_retries=1000,
            retry_delay=5,
        )
        mirroring = Mirroring(
            chat_mapping=chat_mapping,
            database=database,
            client=client,
            logger=logger,
            broadcast_channel=broadcast_channel,
            notifier=notifier,
            chat_names_key=project_key,
            sink=LiveSink(project_key, notifier, chat_mapping) if project_key else None,
            history=(lambda client, processor: history(client, database, logger, processor))
            if history else None,
            others=[_hosted_mirroring(item, database, client, log_level, account) for item in others],
        )
        cancel_on_sigterm()
        await mirroring.run()
    except asyncio.CancelledError:
        pass
    finally:
        await database.close()
        await runner.cleanup()


def _hosted_mirroring(item: Hosted, database, client, log_level: str,
                      account: Optional["AccountPace"] = None) -> Mirroring:
    """Another project's mirror on this one's client: its own logger
    (``telemirror@<key>``: its lines and notices told apart), sink and drip —
    at ``account``'s pace with the others' on the account."""
    from telemirror.past import drip_history, drip_logger, history_pairs

    key, mapping, broadcast_channel = item
    logger = setup_stdout_logger(f"telemirror@{key}", log_level)
    notifier = BotNotifier.from_env(key, "live")
    history = None
    if history_pairs(mapping, drip=True):
        setup_stdout_logger(drip_logger(key), "DEBUG" if log_level == "DEBUG" else "INFO")
        drip = functools.partial(drip_history, chat_mapping=mapping, key=key, account=account)
        history = lambda client, processor: drip(client, database, logger, processor)  # noqa: E731
    return Mirroring(
        chat_mapping=mapping,
        database=database,
        client=client,
        logger=logger,
        broadcast_channel=broadcast_channel,
        notifier=notifier,
        chat_names_key=key,
        sink=LiveSink(key, notifier, mapping, logger),
        history=history,
    )


def _mirror_of(key: str) -> Tuple[dict, Optional[int]]:
    """A project's chat mapping and broadcast channel, read as its own mirror
    reads them (``telemirror.config`` run as that project). Raises as that would."""
    before = os.environ.get("TELEMIRROR_PROJECT")
    os.environ["TELEMIRROR_PROJECT"] = key
    try:
        with warnings.catch_warnings():  # its own namespace, as intended: not the imported module
            warnings.filterwarnings("ignore", "'telemirror.config' found in sys.modules", RuntimeWarning)
            found = runpy.run_module("telemirror.config")
    finally:
        if before is None:
            del os.environ["TELEMIRROR_PROJECT"]
        else:
            os.environ["TELEMIRROR_PROJECT"] = before
    return found["CHAT_MAPPING"], found["BROADCAST_CHANNEL"]


def _pairs(mapping: dict) -> set:
    return {(source, target) for source, targets in mapping.items() for target in targets}


# The notices of ``_not_mirrored`` still being sent: waited for at exit, all
# together, ``NOTICE_EXIT_WAIT_SEC`` at most.
_notices: List[threading.Thread] = []


def _join_notices() -> None:
    deadline = time.monotonic() + NOTICE_EXIT_WAIT_SEC
    for thread in _notices:
        thread.join(max(0.0, deadline - time.monotonic()))


def _not_mirrored(other: projects.Project, problem: str, logger: logging.Logger) -> None:
    """Logged, and told to the admins under ``other``'s name — by itself: the
    mirror's notices (``NoticeLogHandler``) aren't set up yet. In the
    background: the mirror's start doesn't wait on the Bot API; a process
    stopping meanwhile waits for it ``NOTICE_EXIT_WAIT_SEC`` at most."""
    text = f"Project «{other.name}» is not mirrored{problem}"
    logger.error(text)
    if notifier := BotNotifier.from_env(other.key, "live"):
        thread = threading.Thread(target=notifier.send_sync, args=(f"‼️ Ошибка: {text}",), daemon=True)
        thread.start()
        if not _notices:
            atexit.register(_join_notices)
        _notices.append(thread)


def hosted(key: str, chat_mapping: dict, logger: logging.Logger) -> List[Hosted]:
    """The other projects on this project's session whose mirror is turned on
    — hosted by this process. One whose config is broken is left out, and a
    (source, target) pair a project here copies already is left out of the
    later one (``_not_mirrored``: the admins are told) — the rest go on."""
    on = set(projects.autostart_units())
    taken = _pairs(chat_mapping)
    out: List[Hosted] = []
    for other in projects.sharing_session(projects.load_project(key)):
        if other.live_unit not in on:
            continue
        try:
            mapping, broadcast_channel = _mirror_of(other.key)
        except Exception as e:  # noqa: BLE001 - its config, whatever is wrong with it
            _not_mirrored(other, f": its config is broken. {type(e).__name__}: {e}", logger)
            continue
        if overlap := _pairs(mapping) & taken:
            _not_mirrored(other, f" — {', '.join(f'{s} → {t}' for s, t in sorted(overlap))}: "
                          "another project on this account copies it already", logger)
            mapping = {source: kept for source, targets in mapping.items()
                       if (kept := {t: c for t, c in targets.items() if (source, t) not in overlap})}
        taken |= _pairs(mapping)
        out.append((other.key, mapping, broadcast_channel))
    if out:
        logger.info(f"Hosting on this session too: {', '.join(k for k, _, _ in out)}")
    return out


async def wait_turn(session_file: str, unit: str, host: str, port: int, logger: logging.Logger) -> None:
    """Another process holds the session — this project's mirror runs there.
    Up meanwhile (systemd, the health check), taking the lock once it's free."""
    runner = await serve_health_endpoint(host, port)
    try:
        sdnotify.notify("READY=1")
        logger.info("The session is in use by another project's mirror: this project is mirrored there")
        while True:
            try:
                lock_session(session_file, wait=0, owner=unit)
                return
            except SessionBusy:
                sdnotify.notify("WATCHDOG=1")
                await asyncio.sleep(WAIT_TURN_SEC)
    finally:
        await runner.cleanup()


def main():
    config_read = time.time()  # its own config: read here, before the session's lock (the panel's «not applied»)
    from telemirror.config import (
        API_APP_VERSION,
        API_DEVICE_MODEL,
        API_HASH,
        API_ID,
        API_LANG_PACK,
        API_SYSTEM_LANG_CODE,
        API_SYSTEM_VERSION,
        BROADCAST_CHANNEL,
        CHAT_MAPPING,
        DB_URL,
        HOST,
        LOG_LEVEL,
        PORT,
        SESSION_FILE,
        SESSION_STRING,
        TELEMIRROR_PROJECT,
    )
    from telemirror.past import DRIP_LOGGER, AccountPace, drip_history, history_pairs

    drips = bool(history_pairs(CHAT_MAPPING, drip=True))
    if drips:
        # INFO at least whatever LOG_LEVEL: the panel reads the drip's state
        # («done», pairs done) from these lines in the journal.
        setup_stdout_logger(DRIP_LOGGER, "DEBUG" if LOG_LEVEL == "DEBUG" else "INFO")

    if sys.platform == "win32":
        if DB_URL is not None:
            # required by psycopg async pool on windows platform
            asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    else:
        import uvloop

        uvloop.install()

    logger = setup_stdout_logger("telemirror", LOG_LEVEL)
    if SESSION_FILE:
        unit = f"telemirror@{TELEMIRROR_PROJECT}.service" if TELEMIRROR_PROJECT else ""
        try:
            lock_session(SESSION_FILE, owner=unit, config_read=config_read)
        except SessionBusy as e:
            if not TELEMIRROR_PROJECT:
                sys.exit(str(e))
            asyncio.run(wait_turn(SESSION_FILE, unit, HOST, PORT, logger))
            # Its project and config as read before the wait — maybe changed
            # since, even moved to another session: the process starts over,
            # reading them now. In place (the same pid, for systemd): not a
            # restart counted against the unit's limits. The lock goes with
            # the old image (its fd is closed on exec) and is taken again: while
            # the new one starts, another waiting mirror may take it instead and
            # host the session — this one then waits again. Either way one
            # process hosts it; the posts of the gap are its catch-up's.
            logger.info("The session is free: starting over to host it")
            sys.stdout.flush()
            os.execv(sys.executable, sys.orig_argv)
    # Read after the lock: the projects turned on by then.
    others = hosted(TELEMIRROR_PROJECT, CHAT_MAPPING, logger) if TELEMIRROR_PROJECT and SESSION_FILE else []
    account = AccountPace()

    asyncio.run(
        run_telemirror(
            db_url=DB_URL,
            api_id=API_ID,
            api_hash=API_HASH,
            api_device_model=API_DEVICE_MODEL,
            api_system_version=API_SYSTEM_VERSION,
            api_app_version=API_APP_VERSION,
            api_lang_pack=API_LANG_PACK,
            api_system_lang_code=API_SYSTEM_LANG_CODE,
            session_string=SESSION_STRING,
            chat_mapping=CHAT_MAPPING,
            logger=logger,
            host=HOST,
            port=PORT,
            broadcast_channel=BROADCAST_CHANNEL,
            project_key=TELEMIRROR_PROJECT,
            # one per process, so per account: its projects' drips at one pace
            history=functools.partial(drip_history, account=account) if drips else None,
            others=others,
            log_level=LOG_LEVEL,
            account=account,
        )
    )


if __name__ == "__main__":
    main()
