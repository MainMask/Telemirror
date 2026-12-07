"""One process per session file (two would split the updates and risk
AUTH_KEY_DUPLICATED — see ``telemirror.misc.session_lock``). The live mirrors
of the projects on one session run together, in one process
(``telemirror.live``): starting or stopping one restarts the others, so it
picks up the change. A history replay or a task has the session to itself:
starting one stops whatever else holds that session; the live mirrors stopped
so are brought back once that unit is over (the watcher calls ``due``). Kept
in ``projects/.resume.json`` so a panel restart doesn't strand a paused mirror."""

import asyncio
import json
import logging
import time

from bot import settings, status
from bot.runtime import Runtime
from bot.systemd import Systemd, SystemdError
from telemirror import projects
from telemirror.projects import Project

logger = logging.getLogger(__name__)
# start() and due() each read the file, wait on systemctl, then write it: one at
# a time, or the later write drops what the other added (a paused mirror never
# brought back), and two starts on one session could both find it free.
_lock = asyncio.Lock()


def _file():
    return projects.PROJECTS_DIR / ".resume.json"


def load() -> list:
    try:
        return json.loads(_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []


def _save(entries: list) -> None:
    _file().parent.mkdir(parents=True, exist_ok=True)
    projects.write_json(_file(), entries)


async def start(sysd: Systemd, runtime: Runtime, project: Project, unit: str, restart: bool = False) -> list:
    """Start ``unit`` of ``project``: first stop the other units on its session
    that it can't run beside (returned as [(project, unit)]) — for a replay / a
    task every one, the live mirrors among them paused till it's over (``due``);
    for a mirror the replays and tasks, the other mirrors restarted after it so
    the session's one process mirrors it too. ``restart``: a running mirror is
    restarted (its project may have moved to another session)."""
    async with _lock:
        holders = await status.session_holders(sysd, project, besides=unit, strict=True)
        mirror = unit == project.live_unit
        mirrors = [(p, u) for p, u in holders if u == p.live_unit]
        if mirror:
            holders = [h for h in holders if h not in mirrors]
        for _, u in holders:
            await sysd.stop(u)
        # The runs stopped here hand over the mirrors paused for them: resumed when
        # they stop, those would kill this unit (Conflicts=).
        stopped = {u for _, u in holders} | {unit}
        loaded = load()
        taken = [u for e in loaded if e["after"] in stopped for u in e["resume"] if u != unit]
        entries = [e for e in loaded if e["after"] not in stopped]
        if mirror:
            lives = []
        else:
            lives = list(dict.fromkeys([u for p, u in holders if u == p.live_unit] + taken))
        if lives:
            entries.append({"after": unit, "resume": lives, "at": time.time(), "seen": False})
        if entries != loaded:  # a pause dropped (this unit among it) or added
            _save(entries)
        try:
            # a mirror is turned on for good (boot included); a replay / a task runs once
            if restart:
                await sysd.restart(unit)
            elif mirror:
                await sysd.enable(unit)
            else:
                await sysd.start(unit)
            if mirror:
                # after it's on the boot list: the session's process reads that list at its start
                for _, u in mirrors:
                    await sysd.restart(u)
        finally:
            # a mirror: the pause of these is dropped from the file above — brought
            # back even when systemctl failed here, or nothing would
            for u in taken if mirror else []:  # paused for a run stopped here: back now, beside this one
                try:
                    await sysd.start(u)
                except (SystemdError, ValueError) as e:  # ValueError: its project was deleted
                    logger.warning("panel: resuming paused %s failed: %s", u, e)
        runtime.mark_started(unit)
        logger.info("panel: started %s (paused: %s)", unit, [u for _, u in holders] or "nothing")
        return holders


async def reload(sysd: Systemd, project: Project) -> list:
    """Restart the other projects' live mirrors running on ``project``'s
    session: their one process then reads again which projects it mirrors
    (``project`` turned off, deleted or moved to another session). Returns them."""
    async with _lock:
        mirrors = [u for p, u in await status.session_holders(sysd, project, besides=project.live_unit)
                   if u == p.live_unit]
        for u in mirrors:
            await sysd.restart(u)
        return mirrors


async def due(sysd: Systemd) -> list:
    """Bring back the mirrors paused for units that are over; returns the
    (finished unit, resumed units) pairs."""
    async with _lock:
        entries, keep, done = load(), [], []
        if not entries:
            return []
        known = {u for p in projects.list_projects() for u in p.units}
        for entry in entries:
            # A deleted project's unit is over: the deletion turned it off (and
            # systemctl isn't asked about units of no project).
            if entry["after"] in known:
                st = await status.unit_state(sysd, entry["after"])
                if st is None:
                    keep.append(entry)  # systemctl failed this round
                    continue
                if st.running:
                    keep.append({**entry, "seen": True})
                    continue
                if not entry["seen"] and time.time() - entry["at"] < settings.START_GRACE_SEC:
                    keep.append(entry)  # its start is still queued
                    continue
            resumed = []
            for unit in entry["resume"]:
                try:
                    await sysd.start(unit)
                    resumed.append(unit)
                except Exception as e:  # noqa: BLE001 - one bad unit must not block the others
                    logger.warning("panel: resuming %s failed: %s", unit, e)
            done.append((entry["after"], resumed))
        if keep != entries:
            _save(keep)
        return done
