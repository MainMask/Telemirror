# Telemirror

Telegram channel mirror on the client API (Telethon).

![Python](https://img.shields.io/badge/python-3.13%2B-blue)

- Live copying of posts, edits, deletes and pins
- Channels, chats and forum topics: one-to-one, many-to-one, many-to-many
- Filters: word replacement, formatting, skipping by keyword, watermark removal and more
- History replay, maintenance tasks and a Telegram control panel

## Setup

1. **Session.** `python -m telemirror.login` signs in interactively (phone, code, 2FA) and saves `sessions/<phone>.jsession`. `--import PATH` takes an account signed in elsewhere: a `tdata` folder or its ZIP, or a `.session` with its `.json`.
   The file holds the session and the app credentials, so `API_ID` / `API_HASH` / `SESSION_STRING` / `API_*` aren't needed. The 2FA password isn't stored.
   ❗ Don't use your own account.
2. **Database.** PostgreSQL, or `USE_MEMORY_DB=true` for tests only (see [the note below](#in-memory-database)).
3. **`.env`.** Start from [.env.example](.env.example) (full list of variables).
4. **Mirror config.** A project's own (named in `projects/<key>/project.yml`, edited by the panel), or `.configs/mirror.config.yml` for a run without a project. Example: [mirror.config.yml-example](.configs/mirror.config.yml-example).
5. **Channels.** The account must have joined every source and target. Channel IDs: [@messageinformationsbot](https://t.me/messageinformationsbot).

> ⚠️ A `.jsession` file (and `SESSION_STRING`) is full access to the account. `telemirror.login` writes it as `chmod 600`; do the same for `.env`. Never commit either (`sessions/` and `*.jsession` are git-ignored).
>
> ⚠️ Copying from channels with [restricted saving content](https://telegram.org/blog/protected-content-delete-by-date-and-more) may get the account banned.

<details>
<summary><b>.env</b> essentials</summary>

```bash
SESSION_FILE=sessions/79990000000.jsession   # for a run without a project
# or, without a session file:
# API_ID=...  API_HASH=...  SESSION_STRING=...

USE_MEMORY_DB=false
DATABASE_URL=postgres://user:pass@host/dbname   # or DB_NAME / DB_USER / DB_HOST / DB_PASS
LOG_LEVEL=info                                  # debug | info | warning | error | critical

# Optional, against bans/logouts (https://github.com/LonamiWebs/Telethon/issues/4051):
# API_SYSTEM_VERSION=4.16.30-vxCUSTOM  API_DEVICE_MODEL=Desktop  API_APP_VERSION=1.0
```
</details>

### Mirror config

```yaml
# Global filters, applied in order (names from telemirror/messagefilters)
filters:
  - ForwardFormatFilter:
      format: "{message_text}\n\nForwarded from [{channel_name}]({message_link})"
  - EmptyMessageFilter
  - UrlMessageFilter:
      blacklist: !!set
        ? t.me
  - SkipUrlFilter:
      skip_mention: false

# Global settings
disable_edit: true
disable_delete: true
mode: copy            # or forward

directions:
  - from: [-1001, -1002, -1003]
    to: [-100203]

  - from: [-1000#3]   # topic to topic
    to: [-1001#4]

  - from: [-100226]
    to: [-1006, -1008]
    # Per-direction overrides
    disable_edit: false
    mode: forward
    filters:
      - SkipWithKeywordsFilter:
          keywords: !!set
            ? "stopword"       # a word
            ? "r'badword.*'"   # a regex
```

- Filter arguments are the filter's constructor arguments in YAML.
- `UrlMessageFilter` removes a filtered link hidden under a word, the word stays. `hidden_link: "https://t.me/ours"` leads it there instead; `hidden_link_rules: {"support": "https://t.me/help", "r'crypto'": ""}` — by the word and what stands before it in its line (the first match wins, an empty link: removed); `hidden_link_max: N` — a post with more of them (a table of contents) has them removed. In the panel: the filter's card.
- `mode: forward` sends the original as is, so only skip/allow filters work with it; a filter that changes text or media requires `mode: copy`.
- The config is strict: an unknown key or a value of the wrong type (`"false"` in quotes, a list written as a string) is an error.

## Run

On a Linux VPS under systemd (the supported way): see [Deployment](#deployment-systemd).

### Locally (macOS)

```bash
python3.13 -m venv .venv && source .venv/bin/activate
bash install.sh
TELEMIRROR_PROJECT=<key> python -m telemirror.live  # a project's mirror
python -m telemirror.live                           # or: SESSION_FILE + .configs/mirror.config.yml
```

> ⚠️ Removing a source's watermark from photos (`remove_watermark: true`) needs LaMa, which `install.sh` doesn't install (~790 MB); without it photos are copied with the watermark. Linux only: there are no torch wheels for Intel Mac or for Python 3.13 on Apple Silicon. In the active venv:
>
> ```bash
> pip install "simple-lama-inpainting==0.1.2" --no-deps  # its pillow<10 pin doesn't build on Python 3.12+
> pip install "torch==2.5.1" --index-url https://download.pytorch.org/whl/cpu
> ```

## Optional settings

| Variable | Default | Description |
|---|---|---|
| `BROADCAST_CHANNEL` | — | Channel copied to **all** targets: full sync on start, then live. Filters and `mode` don't apply. |
| `BROADCAST_TARGETS` | all targets | Comma-separated targets for the broadcast (`-100id` or `-100id#topic`). |
| `BROADCAST_SEND_DELAY` | `0.5` | Seconds between sends during broadcast sync. |
| `SEND_DELAY` | `0.5` | Seconds between sends for live directions. |

The channels can also be set in the YAML, which wins over `.env`.

`dedup_hours: N` (YAML, project-wide or per direction; ⚙️ Настройки проекта → 🧬 Без дублей) — a post isn't copied to a channel that got the same text and photos/videos (without media — the same text of 20+ characters) from another source within N hours. A re-uploaded photo is a different file and isn't caught. History replay honours it too. Not for comments (`comments_of`).

`comments_of: -100id` (YAML, a direction) — the source is the discussion group (comments) of this source channel, the target — the discussion group of that channel's target. Comments go under our copies of their posts; the channel's posts in the group aren't copied (Telegram puts ours there itself). Link our group to our channel **before** copying: posts sent earlier get no comments. The channel's direction must stand above this one. Not with `mode: forward`, `drip` (the channel's too) or topics. The replay reads the group without joining it; new comments reach the live mirror only if the account is a member.

Links to messages of a project's sources (and to their topics and comments) lead to our copies, in whichever of the project's targets they are; without a copy, and for private chats that aren't copied, — to `fallback_link_url`.

`footer: "🤝 [OTC](https://t.me/otc) | ⭐️ [Звёзды](https://t.me/stars)"` (YAML, project-wide or per direction; ⚙️ Настройки проекта → 📎 Подвал, a direction's card → 📎 Подвал) — added after each copied post's text (not to stickers, round videos, polls or dice), in Telegram markdown (`[text](url)`, `**bold**`, `__italic__`); in the panel links and bold made in Telegram are turned into it. A direction's own `footer:` replaces the project's, `footer: ''` (`0` in the panel) — none. It's kept on top of the direction's `filters:`, own or shared; `{` and `}` aren't allowed in it. A `mode: forward` direction doesn't take the project's; its own is refused. A text post it takes over 4096 characters is sent in parts, the footer ending the last; an edit then reaches only the first part.

#### In-memory database

`USE_MEMORY_DB=true` keeps at most 100 messages for the whole process. Older ones are evicted, which breaks dedup, edits, deletes, broadcast resync and re-copying failed posts (they may land twice after a restart). Use PostgreSQL for 24/7.

### Not-copied posts and the weekly report

A project's mirror keeps in `projects/<key>/`:

- `failed.json` — posts it couldn't copy to some channel, with the reason (last 300, up to 14 days). Admins get at most one summary a minute with **♻️ Повторить все**; the project's **❗ Не скопировано** screen copies one or all again, or clears the list. A retry fetches the post from the source again and sends it only where it's missing.
- `stats.json` — daily counters per direction (copied, filtered, repeats, failed), 35 days. `python -m telemirror.report` (Mondays 10:00, or ⚙️ Настройки → 📈 Сводка за неделю) sends each project's week: totals, silent directions, the most failing ones, those where filters drop ≥90%.

### Rich posts

A rich post (blocks: headings, paragraphs, photos, tables) is copied as one only by an account with Telegram Premium: Telegram refuses it to others. Without Premium it's sent as a regular post: its photos and files in albums of up to 10 (photos and videos together, audio apart, other files apart; a GIF, a sticker, a round video or a voice note alone; a protected video over 2 GB cut into parts, another file over it left out: a note after the text, a notice to the admins — in regular posts and albums too, and an album's video whose parts would take it past 10; such a copy isn't edited after the source, a notice tells the admins), all or none (one not sent — those sent are deleted, the post is listed in ❗ Не скопировано; ones not deleted, the mirror stopping, are kept as its copy), then its text (headings in bold, a table's rows as `cell | cell`, custom emoji as plain emoji) in messages of up to 4096 characters and 100 styles or links. The mirror tries the rich copy first: once refused (Premium ran out, or there's none), it sends regular posts straight till a restart — restart it after buying Premium.

- Link buttons in its text («pills»: an emoji and a word) or in a row of buttons are copied as they are with Premium, and as words with links (`🤝 OTC | 🔧 VPN`) without; their links are rewritten and filtered as the post's other links. Other buttons (a bot's) become their text (in a row — are left out with Premium).
- The filters see its text, links and photos as a regular post's (stop-words, link blacklists, the watermark, the re-upload of protected media). Filters that change the text apply to a rich copy too, in its blocks: `KeywordReplaceFilter` in each text (not to a word a style cuts in two), `UrlMessageFilter` to its links, mentions and link buttons, `ForwardFormatFilter` and `footer:` as paragraphs before and after it, `StripFooterFilter` cutting its last paragraphs (one holding more than the tail stays whole).
- Its t.me links are rewritten, the history replay's second pass included.
- An edit at the source reaches a rich copy as a whole (its photos, as filtered at the send, kept while the post's are the same), and the texts of one sent as a regular post (its photos stay as they were; when the edit changes how many messages its text takes, that copy isn't edited).

## History replay (`telemirror.past`)

Replays a channel's history through the mirror for the directions with `past_mode:`.

```bash
TELEMIRROR_PROJECT=<key> python -m telemirror.past   # = ⏪ Старые посты in the panel
```

It uses the project's session, so the mirror is paused meanwhile (the panel does this). Progress is checkpointed per message — a rerun resumes. A second pass rewrites cross-channel links in the copies.

**Drip** spreads the history out instead of copying it at once; the live mirror does it in the background without stopping (`telemirror.past` skips these directions):

```yaml
directions:
  - from: [-1001111111111]
    to: [-1002222222222]
    past_mode:
      last_n: 500                      # or since_date / full_history
      drip: {posts: 5, minutes: 45}    # or drip: {seconds: 30}
```

- One post every `M*60/N` seconds per project (not per pair): the pairs take turns. An album counts once; posts already copied or filtered out cost nothing.
- Projects on one account (one process) share it: the account posts no faster than the fastest of their paces, each project no faster than its own.
- The pass ends at the newest post seen at its start. A restart resumes from the checkpoint and waits out the rest of the interval.
- A finished pair isn't copied again on later starts unless the history choice changes or its target is cleared by `clear_channels`.
- Progress goes to the journal (the last line is shown in ⏪ Старые посты); admins are told when a pair gives up, a post is skipped, and when it's done.

## Maintenance tasks (`telemirror.tasks`)

Run as `TELEMIRROR_PROJECT=<key> python -m telemirror.tasks.<task>` or from the panel (🛠 Инструменты, which pauses the mirror). By hand, stop the mirror first: one session runs one process. Most tasks take `--dry-run` and `--yes` (skip confirmation).

| Task | What it does |
|---|---|
| `check_access` | Read-only: the account sees every source and may post in every target (topics aren't checked). Writes `projects/<key>/access.json`. |
| `sync_pins` | Mirrors the sources' pins onto the targets (needs PostgreSQL and a prior history replay). Also unpins what the source unpinned; `--additive` doesn't. The live mirror copies new pins itself, and after more than 10 minutes down the missed ones (not a comments group's). Both unpin a copy you pinned yourself if the source hasn't it pinned: pin a post of your own instead. `--max-pins N`, `--only DONOR_ID`. |
| `restrict_saving` | Turns on "Restrict Saving Content" in every target, live and course. |
| `anonymize_groups` | In every supergroup where the account is admin: "Remain Anonymous", then "Hide Members" where allowed. |
| `clear_channels` | Deletes all messages in the targets and resets their replay checkpoints, bindings and broadcast state, so the next start copies everything again. |
| `setup_mirrors` | CLI-only wizard for the "❇️ Polyrate" set: finds the sources, creates target channels/topics with avatars, appends directions to the config (backup in `*.bak`). Safe to rerun after a FloodWait. |

## Projects and the control panel (`bot/`)

A **project** is an independent mirror: `projects/<key>/project.yml` names its session, mirror config, icon and health port. Each has systemd units `telemirror@<key>` (mirror), `telemirror-past@<key>` (replay) and `telemirror-task@<key>` (tasks). The mirrors of projects on one session run together, in one process; a replay or a task pauses them. That process mirrors the projects turned on in the panel (`projects/autostart.list`) — start mirrors with ▶️ there, not `systemctl start`; one (source, target) pair belongs to one project per session (the panel refuses a second).

The panel is a separate Bot API bot (aiogram 3, Russian UI) that manages projects from Telegram instead of SSH: `python -m bot` / `telemirror-bot.service`. It drives `systemctl` / `journalctl`, so it needs the [`deploy/`](deploy/README.md) setup.

| Variable | Description |
|---|---|
| `BOT_TOKEN` | From @BotFather. Unset — no panel and no notifications. |
| `BOT_ADMINS` | Comma-separated Telegram user IDs allowed to use it. Required with a token. |

<details>
<summary>Menu</summary>

```
📁 Проекты — list · ➕ Новый проект
└ 🪞 project — ▶️ Запустить / ⏹ Остановить / 🔁 Перезапустить
   ├ 🔀 Направления — sources, targets, send delay, own filters; 📢 Рассылка
   ├ 🧹 Фильтры — add, edit, reorder, delete
   ├ ⏪ Старые посты — run/pause the replay, what to copy, delay, 🐢 Темп (drip)
   ├ 🛠 Инструменты — the tasks above: 🔍 Проверить → ▶️ Выполнить, 📄 Журнал
   └ ⚙️ Настройки проекта — edits, deletes, mode, fallback link, 🧬 Без дублей, rename, icon,
       account, delete; 💾 Файл настроек (download / upload with diff and validation / roll back)
📊 Статус (/status) — every project's units and journals
⚙️ Настройки — health/restart timers, 👤 Аккаунты (sign in by phone, upload a session)
```
</details>

- **Notifications.** Admins (who have pressed /start) are told when a run finishes, a mirror crashes, restarts or enters `failed` (the last via `OnFailure=`, even with the panel down). Mirrors send their own warnings and errors (merged, ≤10 a minute), private messages to the account and skipped posts, each with a 📊 Статус и журнал button.
- **Accounts.** Sign in by phone in the bot (the code and password messages are deleted, the password isn't stored; an abandoned sign-in expires in 15 min), or upload a session: a `tdata` ZIP, a `.session` with its `.json`, a ZIP of those, or a `.jsession`. One account per upload.
- **Channels** are given by ID, by a forwarded post, or with 📇 Выбрать из списка, and shown by title from `projects/<key>/chats.json`.
- **Config writes** keep comments, make a `*.bak`, refuse if the file changed by hand meanwhile, and are validated in a subprocess first — an invalid config is never written. Unapplied changes go live at the daily 04:00 restart.
- **Project vs direction settings.** Edits, deletes, mode, fallback link and history are set for the whole project; a direction's own value written in the file is shown (✳️) but not edited. Adding a filter to a direction copies the project's filters into its own list first; deleting its last own filter returns it to the project's.
- Only in the file (💾 Файл настроек → 📤 Загрузить): `MappedNameForwardFormat` and filter arguments of unsupported types.

## Backups

Weekly on Sundays at 05:00 every admin of the panel receives a ZIP with the database (`database.sql`), `sessions/`,
`projects/` and `.configs/` (not included: `.env`). The archive holds session keys — store it securely.

Restore: [deploy/README.md → Backups](deploy/README.md#backups).

## Deployment (systemd)

systemd units for the mirrors, history replay, maintenance, the panel, alerts, backups and timers, the installer and the
update steps: [deploy/README.md](deploy/README.md) (`deploy/bootstrap.sh` installs them). Check the installation with
`python -m telemirror.selfcheck` (or ⚙️ Настройки → 🩻 Диагностика сервера in the panel).
