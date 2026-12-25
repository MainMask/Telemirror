"""deploy/polkit/50-telemirror.rules and telemirror-autostart.service's filter: they let through exactly the units
the panel drives (no real polkit/systemd: their regexes, read from the files, against the panel's own names)."""
import re
from pathlib import Path

from bot import settings
from telemirror import projects

REPO = Path(__file__).resolve().parent.parent
RULES = (REPO / "deploy" / "polkit" / "50-telemirror.rules").read_text(encoding="utf-8")
AUTOSTART = (REPO / "deploy" / "systemd" / "telemirror-autostart.service").read_text(encoding="utf-8")

# the rule's /^…$/.test(unit) regexes (JS and Python agree on this syntax)
POLKIT = [re.compile(f"^{body}$") for body in re.findall(r"/\^(.+?)\$/\.test\(unit\)", RULES)]
# the autostart's grep -sxE "…" (systemd unescapes \\ to \ before sh sees it)
_GREP = re.search(r'grep -sxE "([^"]+)"', AUTOSTART)
assert _GREP is not None, "telemirror-autostart.service: no grep -sxE filter"
AUTOSTART_RE = re.compile("^(?:" + _GREP[1].replace("\\\\", "\\") + ")$")
KEYS = [projects.make_key(name, set())
        for name in ("Зеркало", "My Project 2", "a" * 50, "!!!", "Цитадель-курсы")]
FOREIGN = ["ssh.service", "cron.service", "telemirror-bot.service", "telemirror-autostart.service",
           "telemirror@../ssh.service", "telemirror@Live.service", "telemirror@live.service.d",
           "x-telemirror@a.service"]


def polkit_allows(unit: str) -> bool:
    return any(r.match(unit) for r in POLKIT)


def test_both_filters_were_read():
    assert len(POLKIT) == 2 and AUTOSTART_RE.pattern


def test_polkit_lets_the_panel_drive_its_units_and_timers_only():
    for key in KEYS:
        project = projects.Project(key, "x", "📁", "s.jsession", "c.yml", 8000)
        assert all(polkit_allows(unit) for unit in project.units), key
    assert all(polkit_allows(timer) for timer in settings.TIMERS)
    assert not any(polkit_allows(unit) for unit in FOREIGN)


def test_polkit_allows_the_verbs_the_panel_uses_and_no_other():
    allowed = set(re.findall(r'verb == "([\w-]+)"', RULES))
    used = set(re.findall(r'self\._control\("([\w-]+)"', (REPO / "bot" / "systemd.py").read_text(encoding="utf-8")))
    assert allowed == used == {"start", "stop", "restart", "reset-failed"}


def test_autostart_starts_live_mirrors_and_timers_only():
    for key in KEYS:
        project = projects.Project(key, "x", "📁", "s.jsession", "c.yml", 8000)
        assert AUTOSTART_RE.match(project.live_unit), key
        assert not AUTOSTART_RE.match(project.past_unit) and not AUTOSTART_RE.match(project.task_unit)
    assert all(AUTOSTART_RE.match(timer) for timer in settings.TIMERS)
    assert not any(AUTOSTART_RE.match(unit) for unit in FOREIGN + ["telemirror@a.service; rm -rf /"])


def test_a_unit_restarted_by_itself_isnt_reported_as_given_up():
    """Without RestartMode=direct systemd fires OnFailure= at every crash, not at the last one."""
    units = [p.read_text() for p in (REPO / "deploy/systemd").glob("*.service")]
    restarted = [u for u in units if "\nRestart=" in u and "\nOnFailure=" in u]
    assert len(restarted) == 3  # the mirror, the replay, the panel
    assert all("\nRestartMode=direct\n" in u for u in restarted)


def test_an_alert_not_delivered_is_sent_again():
    """One alert per failure: Telegram being out at that minute mustn't lose it."""
    unit = (REPO / "deploy/systemd/telemirror-alert@.service").read_text()
    assert "\nRestart=on-failure\n" in unit and "\nRestartSec=60\n" in unit
    # the retries of one alert mustn't use up the starts of the next failure's
    assert "\nStartLimitIntervalSec=0\n" in unit
