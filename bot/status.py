"""Data gathering shared by several screens (no UI text here)."""

import logging
import re
from dataclasses import dataclass, replace
from functools import cached_property
from typing import Any, Optional, Sequence

from bot import configedit, configstore, sessions
from bot.systemd import Systemd, SystemdError, UnitState
from telemirror.projects import Project, ProjectError, load_chat_names, load_project

logger = logging.getLogger(__name__)


async def unit_state(sysd: Systemd, unit: str) -> Optional[UnitState]:
    """None when systemd is unavailable or the query failed (logged)."""
    try:
        return await sysd.show(unit)
    except (SystemdError, ValueError) as e:
        logger.warning("panel: systemctl show %s failed: %s", unit, e)
        return None


def find(key: str) -> Optional[Project]:
    try:
        return load_project(key)
    except ProjectError:
        return None


def _lock_of(project: Project) -> tuple[str, Optional[float]]:
    """The text of ``project``'s session lock file and when it was written
    (by the process that took the session last); ("", None) if there's none."""
    path = project.session_path.with_name(project.session_path.name + ".lock")
    try:
        return path.read_text(errors="replace"), path.stat().st_mtime
    except OSError:
        return "", None


def host_of(project: Project) -> Project:
    """The project whose live mirror process last took ``project``'s session —
    the one process mirroring every project on it (``telemirror.live``): its
    lock file names it. ``project`` itself when it doesn't say."""
    m = re.search(r"telemirror@([a-z0-9-]+)\.service", _lock_of(project)[0])
    host = find(m[1]) if m else None
    if host is None or host.session_path.resolve() != project.session_path.resolve():
        return project
    return host


async def mirror_run(sysd: Systemd, project: Project, st: Optional[UnitState]) -> Optional[UnitState]:
    """The run that has ``project``'s config: its live unit's (``st``), or —
    hosted by another project's process (``host_of``) — that one's. Its
    ``since``: when that process read the config — its own before it took the
    session (up to ``WAIT_SEC`` before: the lock file says when), the hosted
    ones' after (the lock file written). Not systemd's: a mirror's that waited
    for the session and started over in place to host it is the wait's start."""
    if st is None or not st.running:
        return st
    host = host_of(project)
    if host.key != project.key:
        st = await unit_state(sysd, host.live_unit)
        if st is None or not st.running:
            return st
    text, written = _lock_of(host)
    if written is not None and host.live_unit in text:
        read = re.search(r" config-read (\d+)", text) if host.key == project.key else None
        st = replace(st, since=int(read[1]) if read else int(written))
    return st


async def unit_states(sysd: Systemd, units: Sequence[str]) -> list[Optional[UnitState]]:
    """``unit_state`` of several units in one systemctl call (all None if it
    failed). A unit that fails its check (its project just deleted) is None
    alone: the units are then asked one by one."""
    try:
        return await sysd.show_many(units)
    except ValueError:
        return [await unit_state(sysd, unit) for unit in units]
    except SystemdError as e:
        logger.warning("panel: systemctl show of %d unit(s) failed: %s", len(units), e)
        return [None] * len(units)


async def running_units(sysd: Systemd, project: Project, strict: bool = False) -> list:
    """The project's units that are running now. ``strict``: SystemdError when
    systemctl didn't say (an unknown state isn't a stopped one)."""
    states = await unit_states(sysd, project.units)
    if strict and sysd.available and None in states:
        raise SystemdError("systemctl didn't say which units are running")
    return [unit for unit, st in zip(project.units, states, strict=True) if st is not None and st.running]


async def session_holders(sysd: Systemd, project: Project, besides: str = "", strict: bool = False) -> list:
    """(project, unit) running on this project's session — its own units and
    those of the projects sharing the session file — except ``besides``.
    ``strict``: see `running_units` (a start must know what to stop first)."""
    out = []
    for other in sessions.users_of(project.session):
        out += [(other, unit) for unit in await running_units(sysd, other, strict) if unit != besides]
    return out


@dataclass(frozen=True)
class ProjectInfo:
    project: Project
    missing: bool  # no config file
    snapshot: Optional[configstore.Snapshot]  # None: nothing to show / failed
    error: Optional[str]

    @property
    def readable(self) -> bool:
        return self.snapshot is not None

    @property
    def writable(self) -> bool:
        return self.snapshot is not None and not self.missing

    def newer_than(self, st: Optional[UnitState]) -> bool:
        """The config was saved after ``st``'s running unit started: that run
        doesn't have it yet («Изменения ещё не применены»)."""
        return bool(self.snapshot and st and st.running and st.since and self.snapshot.mtime > st.since)

    @property
    def directions(self) -> list:
        return configedit.directions(self.snapshot.data) if self.snapshot else []

    @property
    def data(self) -> Any:
        return self.snapshot.data if self.snapshot else {}

    @cached_property
    def names(self) -> dict:
        """{chat id: title} (``projects/<key>/chats.json``)."""
        return load_chat_names(self.project.key)


# config path → (its file's identity, the parsed snapshot): a tap reads the config
# several times, and the round-trip parse is slow. Read-only: ConfigStore.update
# loads its own copy to mutate.
_snapshots: dict = {}


def project_info(project: Project) -> ProjectInfo:
    path = project.config_path
    try:
        st = path.stat()
    except FileNotFoundError:
        return ProjectInfo(project, True, None, None)
    stamp = (st.st_ino, st.st_mtime_ns, st.st_size)
    cached = _snapshots.get(path)
    if cached is not None and cached[0] == stamp:
        return ProjectInfo(project, False, cached[1], None)
    try:
        snapshot = configstore.load(project)
    except Exception as e:  # noqa: BLE001 - a hand-broken YAML must not kill the screen
        return ProjectInfo(project, False, None, f"{type(e).__name__}: {e}")
    _snapshots[path] = (stamp, snapshot)
    return ProjectInfo(project, False, snapshot, None)
