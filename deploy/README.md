# deploy/ — running Telemirror on a VPS under systemd

The wiring for keeping each project's mirror running 24/7, its history
replays and maintenance runs. Built for bare-metal Ubuntu with systemd — the
only supported deployment.

A **project** is an independent mirror: `projects/<key>/project.yml` names its
session (`sessions/*.jsession`), its mirror config and its health port. Every
unit is a template instantiated per project (`%i` = the project key); the
control panel creates projects, accounts and directions, and starts/stops the
units. Projects on one session file run in turn (one process per session —
`telemirror/misc/session_lock.py`; the panel pauses the other one and brings it
back).

## What's inside

| File | Purpose |
|---|---|
| `bootstrap.sh` | installer (idempotent): the `telemirror` user + swap + units + polkit rule + journal + cron + `daemon-reload` |
| `setup-swap.sh` | idempotent resize of `/swapfile` to 2 GB and `vm.swappiness=10` |
| `systemd/telemirror@.service` | a project's live mirror (`python -m telemirror.live`), 24/7 |
| `systemd/telemirror-past@.service` | a project's history replay of its `past_mode:` directions (`python -m telemirror.past`) |
| `systemd/telemirror-task@.service` | a project's maintenance run started by the panel (`python -m telemirror.tasks.<module>`) |
| `systemd/telemirror-alert@.service` | `OnFailure=`: tells the panel's admins (through its bot) that a unit gave up |
| `systemd/telemirror-autostart.service` | on boot: starts the mirrors and timers turned on in the panel (`projects/autostart.list`) |
| `systemd/telemirror-health.{timer,service}` | every 10 min: alerts if a mirror is flapping or stuck non-active |
| `systemd/telemirror-restart.{timer,service}` | a clean restart of the running mirrors once a day (04:00) |
| `systemd/telemirror-report.{timer,service}` | Mondays 10:00: each project's weekly report to the panel's admins (`python -m telemirror.report`) |
| `systemd/telemirror-backup.{timer,service}` | Sundays 05:00: the backup (database, sessions, projects) to the panel's admins (`python -m telemirror.backup`) |
| `systemd/telemirror-panel.service` | the Telegram control panel bot (`python -m bot`) |
| `systemd/journald.conf.d/telemirror.conf` | `SystemMaxUse=500M` — the journal won't fill up `/var` |
| `polkit/50-telemirror.rules` | lets the `telemirror` user start/stop/restart our units — nothing else |
| `cron.d/telemirror-tmp` | hourly cleanup of orphaned `/tmp/telemirror-tmp-*` files |

## Requirements

- Ubuntu + systemd ≥ 254 (`RestartSteps=`/`RestartMaxDelaySec=`).
- The repo at `/opt/telemirror` (the units' paths are fixed), owned by the
  `telemirror` system user — `bootstrap.sh` creates the user and hands it the
  repo. Everything runs as that user except `telemirror-autostart.service`
  and `telemirror-restart.service` (they only call `systemctl`).
- Python 3.13 through [uv](https://docs.astral.sh/uv/), installed where the
  `telemirror` user can run it:
  `UV_PYTHON_INSTALL_DIR=/usr/local/lib/uv-python uv python install 3.13`.
- A venv at `/opt/telemirror/.venv`, made as the `telemirror` user (see
  Installation); `install.sh` refuses to run without that venv active;
  on Linux it also installs the CPU build of torch — LaMa needs it to remove a
  source's watermark from photos; without it photos keep the watermark.
- `ffmpeg` in `PATH` (`apt install ffmpeg`) — for the video watermark.
- PostgreSQL running locally (`postgresql.service`), with the `telemirror`
  database and role created and matching `.env` (all projects share it).
- `.env` at the repo root: `DB_*`, `PANEL_BOT_TOKEN`, `PANEL_ADMIN_IDS` (alerts
  and the panel go through the bot).
- If networking comes up through systemd-networkd — enable
  `systemctl enable systemd-networkd-wait-online.service`, otherwise
  `network-online.target` won't block the start (not critical: telethon
  reconnects on its own, and `Restart=always` covers the rest).

## Installation

```bash
git clone https://github.com/MainMask/Telemirror.git /opt/telemirror
cd /opt/telemirror
sudo deploy/bootstrap.sh          # the telemirror user, units, polkit — the repo is now its own
sudo -u telemirror env UV_PYTHON_INSTALL_DIR=/usr/local/lib/uv-python \
    uv venv --seed --python 3.13 .venv
sudo -u telemirror bash -c 'source .venv/bin/activate && bash install.sh'
sudo -u telemirror cp .env-example .env && sudo chmod 600 .env   # then fill it in
systemctl enable --now telemirror-panel.service
```

Anything that writes into the repo by hand — `telemirror.login`, `git pull`,
`projects migrate` — runs as `sudo -u telemirror …`: a file root creates there
(a session is `chmod 600`) is one the services can't read.

The script: creates the `telemirror` user and gives it the repo, grows swap,
installs root-owned copies of the units into `/etc/systemd/system/` and the
polkit rule into `/etc/polkit-1/rules.d/`, drops the cron file, runs
`daemon-reload`. It does **not** start any mirror — create a project in the
bot (📁 Проекты → ➕ Новый проект) and press ▶️ Запустить there.

Units are copies, not symlinks into the repo: the repo is the `telemirror`
user's, and a unit file it could edit would run as whatever user it says.

**Turned on for boot = `projects/autostart.list`, not `systemctl enable`.**
The panel starts/stops units through polkit, which can limit start/stop to our
units but not the right to enable unit files (that one would let the user
enable anything). So ▶️/⏹ in the panel start/stop the unit and keep it on the
list; `telemirror-autostart.service` (root, no repo code — a `grep` that lets
only our unit names through) starts the listed ones on boot. By hand:
`systemctl start telemirror@<key>.service` and add the unit to the list.

Then check the whole installation (also ⚙️ Настройки → 🧾 Диагностика сервера
in the bot): `.env`, the bot's token, the database and its tables, the unit
links, the timers, the panel, every project's session, config and mirror.
Read-only; exit code 1 when something is ❌.

```bash
sudo -u telemirror .venv/bin/python -m telemirror.selfcheck
```

Units, the polkit rule and the cron file are copies: after any of them changes
in the repo, re-run `sudo deploy/bootstrap.sh` (the selfcheck says when a unit
differs from the repo's).

## Moving from `/root/telemirror` (running as root)

Before the `telemirror` user the repo lived in `/root/telemirror` and every unit
ran as root. Once:

```bash
systemctl stop 'telemirror@*.service' 'telemirror-past@*.service' telemirror-panel.service
mv /root/telemirror /opt/telemirror
cd /opt/telemirror && git pull
rm -rf .venv                     # a venv records its own path: make it anew (Installation)
sudo deploy/bootstrap.sh         # what was `systemctl enable`d moves to projects/autostart.list
# the venv as in Installation, then:
systemctl enable --now telemirror-panel.service
systemctl start telemirror-autostart.service   # the mirrors that were on
```

A `session:` / `config:` in a `project.yml` given as an absolute `/root/...`
path has to be changed by hand (relative ones — the panel's — move with the repo).

## Migrating from the pre-project units

Before projects there was one mirror (`telemirror.service` on
`.configs/mirror.config.yml`) and a course replay
(`telemirror-past-courses.service` on `.configs/citadel_courses.config.yml`),
both on the `.env` session. Once, after `git pull`:

```bash
cd /opt/telemirror
systemctl disable --now telemirror.service telemirror-panel.service
systemctl stop telemirror-past-courses.service telemirror-past-live.service 2>/dev/null || true
sudo -u telemirror .venv/bin/python -m telemirror.projects migrate   # projects/live + projects/crs, the .env session
sudo deploy/bootstrap.sh                          # new units, the old ones removed
systemctl enable --now telemirror-panel.service   # then ▶️ Запустить on 🪞 live in the bot
journalctl -u telemirror@live.service -f
```

`migrate` keeps the configs where they are and takes the session from `.env`
(`SESSION_FILE`, or `SESSION_STRING` + `API_*` written to
`sessions/live.jsession`); `live` gets `PORT` (8000), `crs` the next one. It
does nothing for a project that already exists.

## A project's mirror

Turned on and off in the panel (▶️ / ⏹), which also keeps it on
`projects/autostart.list` for boot. Its journal:

```bash
journalctl -u telemirror@<key>.service -f
```

Reads the project's config (`project.yml` → `config`). Resyncs against the
`binding_id` table on startup, so a crash doesn't lose messages.

### How it stays up 24/7

| Failure | What happens |
|---|---|
| Crash / OOM-kill / clean exit | `Restart=always`, backoff 10s → 120s |
| Network drop / Telegram DC failure | telethon reconnects on its own (`connection_retries=1000`); the watchdog tolerates being disconnected for up to **30 min**, longer than that triggers a restart with a fresh process |
| **Dead receive loop / hung RPC** | `Type=notify` + `WatchdogSec=600`: a watchdog task does an `updates.GetState` round-trip every 300s (tolerates 3 failures in a row, a FloodWait is fine); no response → `WATCHDOG=1` stops going out → systemd sends `SIGTERM` and restarts it |
| Update dispatch itself is stuck (RPC still alive) | indistinguishable from a genuinely quiet feed → no auto-restart; after 2h with no update at all — a `warning` to the panel's admins |
| Fast crash-loop (<~4 min/iteration) | 15 crashes in an hour → `failed` → `OnFailure=telemirror-alert@` to the admins, the service stays down until `systemctl reset-failed && systemctl start` |
| Slow crash-loop / stuck non-`active` | `telemirror-health.timer` (10 min): alerts on ≥3 restarts in the interval, or stuck in a transitional state (not `active`/`inactive`/`failed`) twice in a row; `failed` itself is `OnFailure=`'s alert |
| Session already in use by another process | the session lock refuses the start (`Session … is in use by …`) instead of splitting updates with it — stop the other one, or let the panel run them in turn |
| Account ban / session revoked | falls into the crash-loop path above → alert; fix: a new sign-in in the bot (⚙️ Настройки → 👤 Аккаунты → 🔑 Войти по номеру), then the project's ⚙️ Настройки проекта → 👤 Аккаунт |
| Slow memory leak | `telemirror-restart.timer` — a clean restart at 04:00 |

Checks:
```bash
systemctl show telemirror@<key>.service -p Type -p WatchdogUSec -p NRestarts
systemctl list-timers 'telemirror-*'
python -m telemirror.health        # a one-off check
python -m telemirror.selfcheck     # the whole installation, ✅ / ⚠️ / ❌
python -m telemirror.report        # the weekly report, now
# simulate a hang — wait ~10 min for the watchdog restart:
systemctl kill -s STOP telemirror@<key>.service
```

## History replay and maintenance

- `telemirror-past@<key>.service` replays the history of the project's
  directions that have `past_mode:`; `telemirror-task@<key>.service` runs
  `check_access` / `restrict_saving` / `sync_pins` / `anonymize_groups` / `clear_channels` with the arguments the panel writes to
  `/run/telemirror-panel/<key>.env` right before the start (a manual
  `systemctl start` without that file fails on purpose).
- Both use the project's session: `Conflicts=telemirror@%i.service` stops its
  mirror. The panel (⏪ Старые посты / 🛠 Инструменты) also stops whatever else
  holds that session, records it in `projects/.resume.json`, and its watcher
  starts those mirrors again once the run is over — whatever the outcome. A run
  started by hand doesn't bring anything back. A mirror started on a session
  another project's mirror holds replaces it for good (that one is disabled):
  one mirror per session.
- The replay has the live mirror's watchdog too (`Type=notify`,
  `WatchdogSec=600`, the same `updates.GetState` probe): only the connection
  is checked, not progress — its FloodWaits may last hours. A dead connection
  → restarted, resumed from its checkpoints; otherwise a hung replay would keep
  the project's mirror stopped. Check: `systemctl show telemirror-past@<key>.service -p Type -p WatchdogUSec`.
- The history replay keeps checkpoints in the DB — an interruption resumes from
  where it left off. A full reset of history and recipients —
  `telemirror.tasks.clear_channels` (in the bot: 🛠 Инструменты → 🧨 Очистка каналов).

## Control panel

```bash
# .env: PANEL_BOT_TOKEN=… and PANEL_ADMIN_IDS=<your Telegram user id>
systemctl enable --now telemirror-panel.service
journalctl -u telemirror-panel.service -f
```

- A separate unit with **no** `Conflicts=` on the mirrors: it stays up while
  they are stopped or crash-looping. It talks to Telegram as a bot; a userbot
  session it opens only for a sign-in by phone. If the panel itself gives up
  (`StartLimitBurst`), `OnFailure=telemirror-alert@` reports it.
- Runs as the `telemirror` user, like the mirrors. It calls `systemctl` only for
  the units of existing projects and the three timers (no user input in argv);
  polkit (`50-telemirror.rules`) lets it start/stop/restart exactly those, and
  `systemd-journal` (`SupplementaryGroups=`) lets it read their journal.
- Notifications: the panel polls `systemctl show` every 30 s and messages the
  admins about finished/failed runs and mirror crashes, and resumes paused
  mirrors.
- Config saves validate the candidate by importing `telemirror.config` in a child
  process (cv2 included) — hence `MemoryMax=600M` on the panel unit.
- Check on first deploy: `systemctl show telemirror@<key>.service --timestamp=unix -p
  ActiveEnterTimestamp` prints `@<unix>` (the card's "unapplied changes" hint
  relies on it; systemd ≥ 251).

## Backups

Every Sunday at 05:00 (`telemirror-backup.timer`, always on — not one of the
panel's switches) every admin of the panel gets a ZIP through its bot: the
database (`database.sql`, a `pg_dump`), `sessions/`, `projects/` and
`.configs/`. Not in it: `.env` (the bot's token is not sent through the bot)
and the sessions' locks. Nothing stays on the server's disk; past Telegram's
50 MB the archive is not sent and the admins are told so. **The archive holds
every account's key — keep it somewhere safe.**

```bash
systemctl start telemirror-backup.service    # one now
journalctl -u telemirror-backup.service
```

Restore (put `.env` back first if the server is new):

```bash
systemctl stop 'telemirror@*.service' 'telemirror-past@*.service' telemirror-panel.service
cd /opt/telemirror
sudo -u telemirror unzip -o /path/to/telemirror_backup_YYYY-MM-DD.zip -x database.sql
sudo -u postgres psql -c 'DROP DATABASE IF EXISTS telemirror' -c 'CREATE DATABASE telemirror OWNER telemirror'
unzip -p /path/to/telemirror_backup_YYYY-MM-DD.zip database.sql \
    | sudo -u postgres psql -d telemirror -v ON_ERROR_STOP=1 -c 'SET ROLE telemirror' -f -
systemctl start telemirror-panel.service telemirror-autostart.service
```

## Memory and monitoring

The server is tight on RAM (2 GB). Units are capped at `MemoryHigh=1100M` /
`MemoryMax=1400M` each — a leak only kills that mirror, not some unrelated process.
Every running mirror takes its own share: plan the RAM per project.

```bash
systemctl status 'telemirror@*'
systemd-cgtop                       # per-cgroup usage
free -h
journalctl -k | grep -i oom        # any OOM-kills?
```

Don't leave the VS Code Remote Server running in production — it uses
~1.2 GB RAM and has caused OOM before.

## Updating

```bash
cd /opt/telemirror && sudo -u telemirror git pull
sudo deploy/bootstrap.sh           # only if deploy/ changed: units, polkit, cron are copies
systemctl restart 'telemirror@*.service' telemirror-panel.service
```

The selfcheck says when `bootstrap.sh` is due (⚠️ Юниты systemd: отличаются …,
❌ … не установлены).

## Notes

- **Single CPU core.** The video watermark is a full re-encode — one pass,
  removal and stamp together — and forwarding everything else waits while it
  runs. A video is only re-encoded when it's ≤ `stamp_video_max_duration_s`
  (300 s) long and its predicted encode time fits `stamp_video_max_encode_s`
  (180 s); anything over is forwarded as-is, unwatermarked. The prediction
  scales `stamp_video_encode_realtime_ratio` (0.73: measured at 1080p on a
  1-vCPU host) by resolution and assumes ~30 fps, so a 60 fps clip takes about
  twice as long as predicted. To watermark longer clips, raise the budget or
  provision 2+ cores; on a different host, re-measure the ratio.
- **`ProtectSystem=strict` is not enabled**: the mirrors write all over the
  repo (`projects/`, `sessions/`, `__pycache__`), and listing every path isn't
  worth it with a dedicated user that owns only the repo. `PrivateTmp`,
  `NoNewPrivileges`, `ProtectSystem=full` and `ProtectHome` are on.
- **The `/tmp` cleanup cron** mainly matters for manual `telemirror.past` runs
  outside systemd — the units themselves clean up their temp files via
  `PrivateTmp=true`.
