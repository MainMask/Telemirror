"""The weekly backup to the panel's admins (as Teleharvester's): the database (pg_dump), the
sessions, the projects (their configs, state) and .configs/ — one ZIP built in memory and sent
through the panel's bot to every admin as a document: nothing is kept on the server's disk, the
chat holds the copies. Not in it: .env (the secrets, known to the owner; the bot's token is not
sent through the bot) and the sessions' locks. Past Telegram's upload limit the archive is not
sent: the admins are told so. Weekly, not daily: each archive holds every account's key — the
fewer copies in the chats, the fewer to leak. Run by ``telemirror-backup.timer`` (Sundays, 05:00).

    python -m telemirror.backup
"""

import asyncio
import io
import logging
import os
import subprocess
import sys
import zipfile
from datetime import date
from typing import Optional

import psycopg
from decouple import AutoConfig
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from telemirror.misc.dsn import env_dsn
from telemirror.misc.log_setup import setup_stdout_logger
from telemirror.notify import BotNotifier
from telemirror.projects import REPO_DIR

logger = logging.getLogger("telemirror.backup")

FOLDERS = ("projects", "sessions", ".configs")
LEFT_OUT = (".lock",)  # a session's lock (telemirror.misc.session_lock): restored, it would mean nothing
DUMP_NAME = "database.sql"
TELEGRAM_UPLOAD_LIMIT = 50 * 1024 * 1024  # the Bot API's sendDocument
DUMP_TIMEOUT_SEC = 300

_env = AutoConfig(search_path=str(REPO_DIR))


def database_dsn() -> Optional[str]:
    """The database as the mirror reaches it; None with USE_MEMORY_DB (nothing to dump)."""
    if _env("USE_MEMORY_DB", default=False, cast=bool):
        return None
    dsn = env_dsn(_env)
    if dsn is None:
        raise RuntimeError("no DATABASE_URL or DB_HOST in .env")
    return dsn


def dump(dsn: str) -> bytes:
    """pg_dump of the database as plain SQL (restored with psql); raises what pg_dump says."""
    # The whole DSN (sslmode and the like too) but the password: that one goes through the
    # environment, never into the process list.
    params = conninfo_to_dict(dsn)
    password = params.pop("password", None)
    env = {**os.environ, "PGPASSWORD": str(password)} if password else None
    argv = ["pg_dump", "--no-owner", "--no-privileges", f"--dbname={make_conninfo('', **params)}"]
    result = subprocess.run(argv, env=env, capture_output=True,
                            timeout=DUMP_TIMEOUT_SEC, check=False)
    if result.returncode != 0:
        # pg_dump starts its own messages with «pg_dump: error:»
        raise RuntimeError(result.stderr.decode(errors="replace").strip() or f"pg_dump exited {result.returncode}")
    return result.stdout


def build(root: str, database: Optional[bytes]) -> tuple[bytes, int, int]:
    """(the ZIP of `root`'s FOLDERS and the dump, files in it, files that could not be read)."""
    buffer, written, skipped = io.BytesIO(), 0, 0
    paths = []
    for folder in FOLDERS:
        for directory, _, names in os.walk(os.path.join(root, folder)):
            paths += [os.path.relpath(os.path.join(directory, name), root) for name in names]
    # strict_timestamps=False: a file dated before 1980 (ZIP's epoch) goes in as 1980, not a crash
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED, strict_timestamps=False) as archive:
        if database is not None:
            archive.writestr(DUMP_NAME, database)
            written += 1
        for name in sorted(paths):
            if name.endswith(LEFT_OUT):
                continue
            try:
                archive.write(os.path.join(root, name), name)
                written += 1
            except OSError:  # removed meanwhile, unreadable
                skipped += 1
    return buffer.getvalue(), written, skipped


def _mb(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} МБ"


async def run(notifier: BotNotifier, root: str, today: date) -> bool:
    """Built and sent (or, too big, told); False if no admin got anything."""
    # A failed dump doesn't cost the week's sessions and projects: they go without it, the caption says why.
    database, why = None, "USE_MEMORY_DB"
    try:
        dsn = database_dsn()
        if dsn is not None:  # "": DATABASE_URL set but empty, libpq's defaults
            database = await asyncio.to_thread(dump, dsn)
    except subprocess.TimeoutExpired:  # its own text is the whole command line
        logger.error("the database is not in the backup: pg_dump timed out")
        why = f"pg_dump: нет ответа за {DUMP_TIMEOUT_SEC} с"
    # ValueError: a bad USE_MEMORY_DB; psycopg.Error: a DSN libpq can't parse
    except (RuntimeError, OSError, ValueError, psycopg.Error) as e:
        logger.error("the database is not in the backup: %s", e)
        why = (str(e).strip().splitlines() or [type(e).__name__])[0]
    data, written, skipped = await asyncio.to_thread(build, root, database)
    note = (f" · не прочитано: {skipped}" if skipped else "") + ("" if database is not None else
                                                                  f" · без базы ({why})")
    if len(data) > TELEGRAM_UPLOAD_LIMIT:
        return await notifier.send(f"⚠️ Бэкап {_mb(len(data))} больше лимита Telegram {_mb(TELEGRAM_UPLOAD_LIMIT)} "
                                   f"— не отправлен. Файлов: {written}{note}.")
    return await notifier.send_document(
        f"telemirror_backup_{today:%Y-%m-%d}.zip", data,
        f"💾 Бэкап за {today:%d.%m.%Y}: {_mb(len(data))}, файлов {written}{note}. Сессии внутри — храните архив "
        "в надёжном месте. Восстановление: deploy/README.md → Backups.")


def main() -> None:
    setup_stdout_logger("telemirror", "INFO")
    notifier = BotNotifier.from_env()
    if notifier is None:
        logger.error("BOT_TOKEN / BOT_ADMINS not set: nobody to send the backup to")
        sys.exit(1)
    sys.exit(0 if asyncio.run(run(notifier, str(REPO_DIR), date.today())) else 1)


if __name__ == "__main__":
    main()
