"""Starting and stopping a project's units — its mirror, its history replay,
its maintenance task — the same way from every screen (📁 Проект, 📊 Статус и журнал,
⏪ Старые посты, 🛠 Инструменты): systemd and the session checked, the restart
cooldown kept, a question first when the start stops something else on the
session (``turns``), then the screen it came from reopened with the outcome."""

import logging
import re
from typing import Optional, Tuple

from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery

from bot import settings, status, texts, turns
from bot.callbacks import NavCB
from bot.registry import YES
from bot.routers._common import (
    ask_confirm,
    confirmed,
    message_of,
    session_ok,
    stale_tap,
    systemd_ready,
)
from bot.runtime import Runtime
from bot.screens import open_screen
from bot.systemd import Systemd, SystemdError, UnitState
from bot.texts import esc, head, unit_label
from telemirror.projects import Project

logger = logging.getLogger(__name__)

STARTING, STOPPING, RESTARTING = "▶️ Запускается.", "⏹ Останавливается.", "🔁 Перезапускается."

_PROGRESS_GREP = r"\[Progress\]|\[PastMode\]"
# telemirror.past's DRIP_DONE / DRIP_STOPPED (not imported: it loads the
# project's config; a test keeps them equal), and its progress line's tail
DRIP_DONE = "[PastMode] drip: done"
DRIP_STOPPED = "drip stopped, the live mirror goes on"
_PAIRS_DONE = re.compile(r"(\d+)/(\d+) pair\(s\) done")


def _lines_of(tag: str) -> str:
    """The journal lines of the mirror's loggers (``telemirror.live``): the
    host's own (``tag`` ""), a hosted project's ``telemirror@<key>`` /
    ``past_mode@<key>`` (``tag`` "@<key>")."""
    return rf"\]:(telemirror|past_mode){tag}: "


def mask(text: str) -> str:
    return text.replace(settings.BOT_TOKEN, "***") if settings.BOT_TOKEN else text


def state_text(project: Project, unit: str, st: Optional[UnitState]) -> str:
    active = st.active if st else None
    state = texts.mirror_state(active) if unit == project.live_unit else texts.task_state(active)
    return f"{texts.state_icon(active)} {state}"


async def last_progress(sysd: Systemd, unit: str, st: Optional[UnitState],
                        project: Optional[Project] = None) -> str:
    """The last progress line of the unit's current run ("" — none, or not
    running). ``project``'s live mirror (a drip): its lines only, from the
    journal of the process mirroring it — maybe another project's (``status.host_of``)."""
    grep = _PROGRESS_GREP
    if project is not None and unit == project.live_unit:
        host = status.host_of(project)
        tag = "" if host.key == project.key else f"@{project.key}"
        grep = _lines_of(tag) + rf".*({_PROGRESS_GREP})"
        if host.key != project.key:
            unit, st = host.live_unit, await status.unit_state(sysd, host.live_unit)
    if st is None or not st.running or not st.invocation:
        return ""
    try:
        return await sysd.journal(unit, 1, st.invocation, grep)
    except SystemdError:
        return ""


def progress_text(line: str) -> str:
    """A `last_progress` line, verbatim."""
    return f"<b>Сейчас:</b> <code>{esc(mask(line))}</code>" if line else ""


async def progress(sysd: Systemd, unit: str, st: Optional[UnitState]) -> str:
    """The last history-replay progress line of the current run, verbatim."""
    return progress_text(await last_progress(sysd, unit, st))


def drip_kind(line: str) -> Tuple[str, str]:
    """The running mirror's drip by its run's last journal line: "done",
    "stopped" (gave up — tried again next start), "idle" (no drip line in this
    run: just started, or a pace set since its start) or "" (under way), and
    how many of its pairs are done then ("3 из 29"; "" — not said yet)."""
    if "[PastMode]" not in line:
        return "idle", ""
    if line.endswith(DRIP_DONE):
        return "done", ""
    if DRIP_STOPPED in line:
        return "stopped", ""
    m = _PAIRS_DONE.search(line)
    return "", f"{m[1]} из {m[2]}" if m else ""


async def drip_state(sysd: Systemd, project: Project, st: Optional[UnitState]) -> Tuple[str, str]:
    """`drip_kind` of the project's live mirror's current run (``st``: its state)."""
    return drip_kind(await last_progress(sysd, project.live_unit, st, project))


def pause_text(holders: list, mirror: bool = False) -> str:
    """What starting touches on the session, for a confirmation ("" — nothing):
    for a run every holder is paused; for a ``mirror`` the runs are stopped,
    the other mirrors restarted (they run together with it — ``turns``)."""
    def names(items: list) -> str:
        return "\n".join(f"• {esc(unit_label(p, u))}" for p, u in items)

    if not mirror:
        return (f"\n\nС этого же аккаунта сейчас работает:\n{names(holders)}\n"
                "Это будет приостановлено и запустится снова, когда закончится.") if holders else ""
    runs = [(p, u) for p, u in holders if u != p.live_unit]
    lives = [(p, u) for p, u in holders if u == p.live_unit]
    text = f"\n\nС этого же аккаунта сейчас работает:\n{names(runs)}\nЭто будет остановлено." if runs else ""
    if lives:
        text += (f"\n\nЗеркала этого же аккаунта работают вместе с ним — они перезапустятся, копирование "
                 f"приостановится на несколько секунд:\n{names(lives)}")
    return text


async def can_start(callback: CallbackQuery, sysd: Systemd, runtime: Runtime, project: Project,
                    unit: str) -> bool:
    """systemd, the session file, the cooldown; False after saying why not."""
    if not await systemd_ready(callback, sysd) or not await session_ok(callback, project):
        return False
    if left := runtime.cooldown_left(unit):
        await stale_tap(callback, texts.COOLDOWN.format(sec=left))
        return False
    return True


async def ask_start(callback: CallbackQuery, state: FSMContext, sysd: Systemd, project: Project, unit: str,
                    question: str, back: NavCB, *, kind: str, always: bool = False,
                    yes: str = YES, **action) -> bool:
    """Ask first (a ``kind`` confirmation) when the start stops something on
    the session, or ``always``; True: nothing to ask — start now."""
    holders = await status.session_holders(sysd, project, besides=unit)
    if not holders and not always:
        return True
    await ask_confirm(callback, state, question + pause_text(holders, unit == project.live_unit), kind, back,
                      yes=yes, p=project.key, unit=unit, **action)
    return False


async def launch(callback: CallbackQuery, sysd: Systemd, runtime: Runtime, project: Project, unit: str,
                 *, restart: bool = False) -> bool:
    """``turns.start`` (the cooldown again: time passed since a question)."""
    if left := runtime.cooldown_left(unit):
        await stale_tap(callback, texts.COOLDOWN.format(sec=left))
        return False
    try:
        await turns.start(sysd, runtime, project, unit, restart=restart)
    except SystemdError as e:
        logger.error("panel: starting %s failed: %s", unit, e)
        await stale_tap(callback, texts.systemd_error(e))
        return False
    await callback.answer(texts.COMMAND_SENT)
    return True


async def ask_stop(callback: CallbackQuery, state: FSMContext, sysd: Systemd, project: Project, unit: str,
                   restart: bool, back: NavCB) -> None:
    """⏹ / 🔁 of a unit: what it means, then «Да»."""
    if not await systemd_ready(callback, sysd):
        return
    if restart:
        what = ("Новые настройки начнут действовать; на несколько секунд копирование приостановится."
                + pause_text(await status.session_holders(sysd, project, besides=unit), mirror=True))
    elif unit == project.live_unit:
        what = ("Новые посты перестанут копироваться, пока вы не запустите снова. Ночной перезапуск "
                "по расписанию остановленное зеркало не включает.")
    elif unit == project.past_unit:
        what = ("В следующий раз копирование истории продолжится с того же места; зеркала, "
                "приостановленные ради него, запустятся снова.")
    else:
        what = "Зеркала, приостановленные ради этого, запустятся снова."
    verb = "🔁 Перезапустить" if restart else "⏹ Остановить"
    await ask_confirm(callback, state, f"{head(verb)} «{esc(unit_label(project, unit))}»?\n\n{what}",
                      "unit_restart" if restart else "unit_stop", back, p=project.key, unit=unit)


@confirmed("unit_stop")
@confirmed("unit_restart")
async def do_stop(callback: CallbackQuery, action: dict, state: FSMContext, project: Project, deps: dict,
                  **_) -> None:
    unit, sysd = action["unit"], deps["sysd"]
    if unit not in project.units:
        await stale_tap(callback)
        return
    restart = action["kind"] == "unit_restart"
    if restart:
        if not await launch(callback, sysd, deps["runtime"], project, unit, restart=True):
            return
    else:
        try:
            # the mirror is turned off for good (not on the next boot either); a run just stops
            await (sysd.disable(unit) if unit == project.live_unit else sysd.stop(unit))
        except SystemdError as e:
            await stale_tap(callback, texts.systemd_error(e))
            return
        if unit == project.live_unit:  # the session's mirror process stops mirroring it
            try:
                await turns.reload(sysd, project)
            except SystemdError as e:  # it is off all the same
                logger.warning("panel: reloading the mirrors of %s failed: %s", project.session, e)
        await callback.answer(texts.COMMAND_SENT)
    await open_screen(NavCB.unpack(action["back"]), message_of(callback), True, deps,
                      note=RESTARTING if restart else STOPPING)


async def journal_text(sysd: Systemd, unit: str, st: Optional[UnitState], grep: str = "",
                       where: str = "") -> str:
    """The unit's last run in the journal ("" — systemd knows nothing of it);
    ``grep``: only those lines, ``where``: whose run it is, said in the heading."""
    if st is None:
        return ""
    try:
        raw = await sysd.journal(unit, settings.JOURNAL_LINES, st.invocation, grep)
    except SystemdError as e:
        raw = str(e)
    raw = mask(raw)[-settings.JOURNAL_MAX_CHARS:]
    return (f"<b>Журнал последнего запуска{where}</b> (последние {settings.JOURNAL_LINES} строк, технические "
            f"подробности):\n<pre>{esc(raw)}</pre>"
            if raw else "<i>Журнал пуст.</i>")


async def hosted_journal_text(sysd: Systemd, project: Project, host: Project) -> str:
    """``project``'s lines in the journal of ``host``'s mirror — the process
    mirroring it (``status.host_of``): its loggers ``telemirror@<key>`` /
    ``past_mode@<key>`` (``telemirror.live``)."""
    st = await status.unit_state(sysd, host.live_unit)
    return await journal_text(sysd, host.live_unit, st, _lines_of(f"@{project.key}"),
                              f" общего процесса аккаунта ({esc(texts.project_label(host))})")
