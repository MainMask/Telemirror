"""Periodic health check of every project's live mirror and history replay
(``telemirror@<key>.service``, ``telemirror-past@<key>.service``) and of the panel — run by
``telemirror-health.timer`` every ~10 min.

``OnFailure=`` only fires once the unit reaches ``failed`` state, which a *slow*
crash-loop (each run survives a few minutes) never does. This catches that: it
alerts when systemd's restart counter climbs fast, or the unit is stuck.

    python -m telemirror.health
"""

import json
import logging
import subprocess
import sys
import time
from pathlib import Path

from telemirror import alert
from telemirror.misc.log_setup import setup_stdout_logger
from telemirror.misc.systemctl import show as _show
from telemirror.projects import list_projects

logger = logging.getLogger("telemirror.health")

_STATE = Path("/run/telemirror-health/state.json")  # RuntimeDirectory= of telemirror-health.service
_FLAP_THRESHOLD = 3  # restarts since last check that count as flapping (or one, two checks in a row)
_FLAP_REMINDER_SEC = 3600  # a loop that goes on is told again no sooner


def _units() -> list:
    return [unit for p in list_projects() for unit in (p.live_unit, p.past_unit)] + ["telemirror-bot.service"]


def _load_state() -> dict:
    try:
        return json.loads(_STATE.read_text())
    except (OSError, ValueError):
        return {}


def _save_state(state: dict) -> None:
    try:
        _STATE.write_text(json.dumps(state))
    except OSError as e:
        logger.warning("failed to write state: %s", e)


def _check_unit(unit: str, prev: dict) -> tuple:
    try:
        props = _show(unit, "NRestarts", "ActiveState")
    except (subprocess.TimeoutExpired, OSError) as e:
        logger.warning("%s: systemctl show failed (%s) — not checked this round", unit, e)
        return [], prev
    if not props.get("ActiveState"):
        # systemctl answered nothing (it failed, e.g. no D-Bus): not a state of
        # the unit — no alert, and the saved one stays for the next round.
        logger.warning("%s: systemctl show gave no state — not checked this round", unit)
        return [], prev
    try:
        nrestarts = int(props.get("NRestarts") or 0)
    except ValueError:
        nrestarts = 0
    active = props.get("ActiveState", "")
    problems = []

    delta = nrestarts - prev.get("nrestarts", nrestarts)
    told, now = prev.get("told", 0), time.time()
    flapping = delta >= _FLAP_THRESHOLD or (delta > 0 and prev.get("delta", 0) > 0)
    # 'failed': it has given up, OnFailure= has told it
    if flapping and active != "failed" and now - told >= _FLAP_REMINDER_SEC:
        told = now
        problems.append(
            f"⚠️ {unit}: падает по кругу — {delta} перезапуск(ов) за 10 минут (всего {nrestarts})"
        )
    # Two consecutive checks stuck outside 'active'/'inactive' = not just a
    # transient restart. 'inactive' is excluded: Restart=always means a crashing
    # unit cycles through activating/failed and essentially never settles into
    # inactive on its own — a stable 'inactive' means it was stopped on purpose
    # (a project that isn't running, a history replay's / task's Conflicts=
    # switch-over, a shared-session pause, an operator's manual stop), not a
    # stuck unit. 'failed' is OnFailure='s alert (telemirror.alert), not this.
    _settled = (None, "active", "inactive", "failed")
    if active not in _settled and prev.get("active") not in _settled:
        problems.append(f"⚠️ {unit}: не работает две проверки подряд (сейчас: {active})")
    return problems, {"nrestarts": nrestarts, "active": active, "delta": delta, "told": told}


def check() -> list[tuple]:
    """``[(unit, problems)]`` for the units with a problem."""
    prev = _load_state()
    state, found = {}, []
    for unit in _units():
        problems, state[unit] = _check_unit(unit, prev.get(unit, {}))
        if problems:
            found.append((unit, problems))
    _save_state(state)
    return found


def main() -> None:
    setup_stdout_logger("telemirror", "INFO")
    result = None
    for unit, problems in check():
        sent = alert.send_alert(
            "\n".join(problems) + "\n\n" + alert.journal_tail(unit)[-2500:], unit
        )
        if sent is False:  # told again at the next check, not in an hour
            state = _load_state()
            state.get(unit, {}).pop("told", None)
            _save_state(state)
        result = False if sent is False or result is False else sent
    sys.exit(1 if result is False else 0)


if __name__ == "__main__":
    main()
