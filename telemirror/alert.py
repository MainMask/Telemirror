"""Send a one-off notice through the control panel bot to its admins
(``BOT_TOKEN`` → ``BOT_ADMINS``, ``telemirror.notify``) — signed
with the failed unit's project and carrying the panel's 📊 Статус и журнал button.

The bot, not an account: with several projects there's no single session to
send from, and an account that was banned or logged out can't report it
itself.

Used by ``telemirror-alert@.service`` (OnFailure=) and by ``telemirror.health``.
Reads only what it needs: ``.env`` keys and the project's ``project.yml`` (never
``import telemirror.config`` — that builds the whole mapping and can raise on a
broken config, exactly when we most need the alert to go out).

    python -m telemirror.alert telemirror@live.service
"""

import logging
import re
import socket
import subprocess
import sys
from datetime import datetime
from typing import Optional
from zoneinfo import ZoneInfo

from decouple import config as _env

from telemirror.misc.log_setup import setup_stdout_logger
from telemirror.misc.systemctl import show
from telemirror.notify import BotNotifier

logger = logging.getLogger("telemirror.alert")

_PROJECT_UNIT = re.compile(r"^telemirror(?P<kind>-past|-task)?@(?P<key>[^.]+)\.service$")
# One-shot jobs (no Restart=): a failure is that run's, nothing gave up restarting
TIMER_JOBS = ("telemirror-backup.service", "telemirror-restart.service")
_IN_THE_BOT = "нажмите «📊 Статус и журнал» и запустите снова. Если опять остановится, причина в журнале."
# What gave up restarting: (what it is and what it means, what to do)
_GAVE_UP = {
    "live": ("Зеркало остановилось после нескольких сбоев и само больше не запустится. "
             "Новые посты не копируются.", _IN_THE_BOT),
    "past": ("Перенос истории остановился после нескольких сбоев и сам больше не запустится. "
             "Скопированное на месте, после запуска продолжит с того же места.", _IN_THE_BOT),
    "bot": ("Бот управления остановился после нескольких сбоев и сам больше не запустится. "
            "Зеркала и переносы работают без него.",
            "на сервере выполните:\nsystemctl reset-failed telemirror-bot && systemctl start telemirror-bot"),
}


def journal_tail(unit: str, lines: int = 15) -> str:
    try:
        out = subprocess.run(
            ["journalctl", "-u", unit, "-n", str(lines), "--no-pager", "-o", "cat"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if out.returncode != 0 and not out.stdout.strip():  # e.g. no access: not "empty"
            return f"(журнал недоступен: {out.stderr.strip()[:200] or f'код {out.returncode}'})"
        return out.stdout.strip() or "(журнал пуст)"
    except Exception as e:  # noqa: BLE001 - best effort
        return f"(журнал недоступен: {e})"


def _failed_state_message(unit: str) -> str:
    match = _PROJECT_UNIT.match(unit)
    if match and match["kind"] == "-task":  # one-shot: no restarts to give up on
        head = f"‼️ {unit}: инструмент закончил работу с ошибкой."
    elif unit in TIMER_JOBS:
        head = f"‼️ {unit} закончилась с ошибкой."
    else:
        what, todo = _GAVE_UP["bot" if match is None else "past" if match["kind"] else "live"]
        head = f"🔴 {what}\n\nЧто делать: {todo}"
    return f"{head}\n\nЖурнал {unit}, последние строки:\n{journal_tail(unit)[-3000:]}"


def notifier_of(unit: str) -> Optional[BotNotifier]:
    """The bot's notifier, signed with ``unit``'s project (when it's one's);
    None when the panel's bot isn't set up."""
    match = _PROJECT_UNIT.match(unit)
    if not match:
        return BotNotifier.from_env()
    kind = {None: "live", "-past": "past", "-task": "task"}[match["kind"]]
    return BotNotifier.from_env(match["key"], kind)


MOSCOW = ZoneInfo("Europe/Moscow")  # the admins' clock, as the panel's (bot.settings.TIMEZONE)


def _stamp(text: str) -> str:
    now = datetime.now(MOSCOW).strftime("%d.%m.%Y %H:%M:%S МСК")
    return f"{text}\n\nсервер: {socket.gethostname()}  •  {now}"


def send_alert(text: str, unit: str = "") -> Optional[bool]:
    """Best-effort: deliver ``text`` about ``unit`` to the panel's admins, never
    raise (an alert must not fail the caller — an OnFailure chain or the health
    timer). Returns None when the bot isn't set up (deliberately nothing to
    do), True if an admin got it, False on a real delivery failure — so the
    caller (a oneshot systemd unit) can surface an actual failed send without
    also flagging the unremarkable "alerting isn't configured" case."""
    try:
        notifier = notifier_of(unit)
        if notifier is None:
            logger.info("BOT_TOKEN / BOT_ADMINS not set — nobody to alert")
            return None
        return notifier.send_sync(_stamp(text))
    except Exception as e:  # noqa: BLE001
        logger.error("failed to send (%s: %s)", type(e).__name__, e)
        return False


def _still_failed(unit: str) -> bool:
    """False when ``unit`` was started (or reset) since: an alert Telegram didn't
    take at once would now be false. A state systemctl can't tell counts as failed."""
    try:
        return show(unit, "ActiveState").get("ActiveState") in (None, "", "failed")
    except (subprocess.TimeoutExpired, OSError):
        return True


def main() -> None:
    setup_stdout_logger("telemirror", _env("LOG_LEVEL", default="INFO").upper())
    if len(sys.argv) != 2:
        sys.exit("usage: python -m telemirror.alert <unit>")
    unit = sys.argv[1]
    if not _still_failed(unit):
        logger.info("%s is no longer failed — nothing to alert about", unit)
        sys.exit(0)
    sys.exit(1 if send_alert(_failed_state_message(unit), unit) is False else 0)


if __name__ == "__main__":
    main()
