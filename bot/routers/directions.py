"""🔀 Направления: the list (🔎 Найти in it), one direction's card, its
channels (📨 Откуда / 🎯 Куда: a list to add to and remove from), ➕ Добавить.
A channel is typed as its id or given by a post forwarded from it. What is
the same for every direction — edits, deletes, mode, history, the link — is
set once for the project (⚙️ Настройки проекта, ⏪ Старые посты); a
direction's own value of those is hand-written and only shown here."""

import logging
from typing import Any, Optional

from aiogram import F, Router
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from bot import configedit, configparse, filtercatalog, settings, status, texts
from bot.callbacks import ActCB, ChoiceCB, NavCB
from bot.configparse import ConfigError
from bot.configstore import ConfigStore
from bot.keyboards.common import button, cancel_kb, choice_kb, markup, paged_rows, pages, pick_kb
from bot.registry import BACK, ROW_REMOVE, SCREENS, TITLES, YES_DELETE, menu_path, title
from bot.routers._common import (
    ask,
    ask_confirm,
    confirmed,
    end_form,
    input_kind,
    message_of,
    on_action,
    project_of,
    remember_chat,
    retry,
    stale_tap,
    start_form,
)
from bot.screens import open_screen, show, view
from bot.states import AddDirection, Input, leave_form
from bot.texts import esc, head
from bot.writes import save, saved_note
from telemirror import stats
from telemirror.projects import Project, load_chat_names

logger = logging.getLogger(__name__)
router = Router(name="directions")

REPLAY = SCREENS["rpl"].title
FIND_MAX = 20  # 🔎 Найти: matches shown
SILENT_DAYS = 7  # 🔇: as the weekly report's «Ничего не пришло за неделю»


def own_settings(d: Any, data: Any) -> list:
    """A direction's hand-written values of the project-wide settings, in words.
    The replay's pause and pace are kept in every direction: its own only when
    they differ between directions (⏪ Старые посты sets one for all)."""
    out = []
    if "mode" in d:
        out.append(f"режим «{texts.mode_text(d['mode'])}»")
    if "disable_edit" in d:
        out.append(f"правки {texts.on_off(not d['disable_edit'])}")
    if "disable_delete" in d:
        out.append(f"удаления {texts.on_off(not d['disable_delete'])}")
    if d.get("fallback_link_url"):
        out.append(f"запасная ссылка <code>{esc(d['fallback_link_url'])}</code>")
    if "footer" in d:
        out.append(f"подвал <code>{esc(d['footer'])}</code>" if d["footer"] else "без подвала")
    pm = d.get("past_mode")
    delays = [settings.REPLAY_DELAY_DEFAULT if v is None else v for v in configedit.replay_delays(data)]
    if isinstance(pm, dict) and pm.get("send_delay") is not None and len(set(delays)) > 1:  # as ⏪ tells
        out.append(f"пауза при копировании истории {esc(pm['send_delay'])} с")
    paces = {configedit.pace_key(v) for v in configedit.replay_paces(data)}
    if isinstance(pm, dict) and pm.get("drip") is not None and len(paces) > 1:
        out.append(f"история порциями: {texts.pace_text(pm['drip'])}")
    return out


def direction(project: Project, index: int, fp: str = "") -> Optional[Any]:
    """The direction at ``index`` — None if gone, or changed when ``fp`` is given."""
    dirs = status.project_info(project).directions
    if not 0 <= index < len(dirs) or (fp and configedit.fingerprint(dirs[index]) != fp):
        return None
    return dirs[index]


def _list(project: Project, page: int = 0) -> NavCB:
    return NavCB(s="dirs", p=project.key, pg=page)


def _card(project: Project, index: int, page: int) -> NavCB:
    return NavCB(s="dir", p=project.key, i=index, pg=page)


# how to give a channel, in every prompt that asks for one (a line of its own)
CHAT_HOW = (f"Нажмите {head(TITLES['pick'])}, перешлите сюда любой пост из канала или пришлите его ID, "
            "например <code>-1001234567890</code> (тема группы — <code>-1001234567890#5</code>).")


def _chats(d: Any) -> list:
    return [*(d.get("from") or []), *(d.get("to") or [])]


def _later(d: Any, names: dict) -> str:
    """The note under a direction whose channels aren't all known by name."""
    return "\n" + texts.NAMES_LATER if texts.any_unnamed(_chats(d), names) else ""


def _quiet(d: Any, counts: dict) -> Optional[int]:
    """stats.quiet_days of the direction's channels (sources × targets)."""
    ids = [[texts.split_ref(r)[0] for r in d.get(k) or []] for k in ("from", "to")]
    return stats.quiet_days(counts, [(s, t) for s in ids[0] for t in ids[1] if s is not None and t is not None])


def _silent(days: Optional[int]) -> bool:
    return days is not None and days >= SILENT_DAYS


def _last_post(days: Optional[int]) -> str:
    if days is None:
        return "пока нет данных"
    if days > stats.KEEP_DAYS:
        return f"больше {stats.KEEP_DAYS} дн. назад"
    return {0: "сегодня", 1: "вчера"}.get(days, f"{days} дн. назад")


def _row(n: int, d: Any, names: dict, own: bool, quiet: Optional[int]) -> str:
    """A direction's button: «3. Источник → Канал» and its marks (``own``:
    own_settings; ``quiet``: _quiet)."""
    marks = (" 🧹" if d.get("filters") else "") + (" ✳️" if own else "") + (" 🔇" if _silent(quiet) else "")
    return (f"{n + 1}. {texts.short_refs(list(d.get('from') or []), names)} → "
            f"{texts.short_refs(list(d.get('to') or []), names)}{marks}")


# ── 🔀 Направления ──────────────────────────────────────────────────────────


@view("dirs")
async def directions_view(message: Message, edit: bool, nav: NavCB, *, project: Project, note: str = "",
                          **_) -> None:
    info = status.project_info(project)
    dirs, names = info.directions, info.names
    count = pages(len(dirs), settings.PAGE_SIZE)
    page = nav.pg % count
    counts = stats.load(project.key)
    owns = [bool(own_settings(d, info.data)) for d in dirs]
    quiet = [_quiet(d, counts) for d in dirs]
    items = [button(_row(n, d, names, owns[n], quiet[n]), _card(project, n, page)) for n, d in enumerate(dirs)]
    if not info.readable:
        body = texts.unreadable(info)
    elif dirs:
        body = f"Всего: <b>{len(dirs)}</b> · стр. {page + 1}/{count}. Каждая строка — откуда → куда."
        if silent := sum(_silent(q) for q in quiet):
            body += f"\n🔇 Молчат {SILENT_DAYS} дней и больше: <b>{silent}</b>."
        if any(d.get("filters") for d in dirs) or any(owns):
            body += "\nЗначки: 🧹 свои фильтры, ✳️ свои настройки в файле."
        if any(texts.any_unnamed(_chats(d), names) for d in dirs):
            body += "\n" + texts.NAMES_LATER
    else:
        body = ("Направлений пока нет. Направление — это откуда (канал-источник) и куда "
                "(ваши каналы) копировать посты.")
    own = paged_rows(items, page, settings.PAGE_SIZE, lambda pg: _list(project, pg))
    hidden: tuple = () if dirs else ("dir_find",)
    await show(message, edit, "dirs", project, body=body, note=note, own=own, pg=page, hidden=hidden,
               writable=info.writable)


@on_action(router, "dir_find")
async def on_find(callback: CallbackQuery, callback_data: ActCB, project: Project, state: FSMContext) -> None:
    await start_form(
        callback, state, Input.value,
        f"{head(title('dir_find'))} — какой канал ищем?\n\n"
        f"Пришлите часть его названия или ID, перешлите пост из канала или нажмите {head(TITLES['pick'])}.\n\n"
        "<i>Поиск идёт и по источникам, и по вашим каналам.</i>",
        _list(project, callback_data.pg), chat=True, data={"kind": "dir_find", "p": project.key},
    )


@input_kind("dir_find")
async def find(message: Message, state: FSMContext, raw: str, data: dict, project: Project, **_) -> None:
    await leave_form(message.chat.id, state)
    info = status.project_info(project)
    names, query, counts = info.names, raw.casefold(), stats.load(project.key)

    def hit(ref: Any) -> bool:
        chat_id = texts.split_ref(ref)[0]
        return query in str(ref) or query in names.get(chat_id, "").casefold()

    found = [(n, d) for n, d in enumerate(info.directions) if any(hit(r) for r in _chats(d))]
    rows = [[button(_row(n, d, names, bool(own_settings(d, info.data)), _quiet(d, counts)),
                    _card(project, n, n // settings.PAGE_SIZE))] for n, d in found[:FIND_MAX]]
    rows.append([button(title("dir_find"), ActCB(a="dir_find", p=project.key)),
                 button(BACK, _list(project))])
    if not found:
        text = f"{head(title('dir_find'))}: «{esc(raw)}» — ничего не найдено."
    else:
        more = f" Показаны первые {FIND_MAX} — уточните запрос." if len(found) > FIND_MAX else ""
        text = f"{head(title('dir_find'))}: «{esc(raw)}» — найдено: <b>{len(found)}</b>.{more}"
    await message.answer(text, reply_markup=markup(rows))


# ── 🔀 Направление ──────────────────────────────────────────────────────────


@view("dir")
async def direction_view(message: Message, edit: bool, nav: NavCB, *, project: Project, note: str = "",
                         **_) -> None:
    info = status.project_info(project)
    d = direction(project, nav.i)
    if d is None:
        await directions_view(message, edit, _list(project, nav.pg), project=project,
                              note=texts.config_error("stale"))
        return
    names = info.names
    filters = d.get("filters")
    delay = d.get("send_delay")
    lines = [
        f"<b>№ {nav.i + 1}</b>",
        f"📨 Откуда: {texts.refs(d.get('from') or [], names)}",
        f"🎯 Куда: {texts.refs(d.get('to') or [], names)}",
        "🧹 Фильтры: " + (", ".join(esc(filtercatalog.display_name(configedit.filter_name(f))) for f in filters)
                         if filters else "общие для проекта"),
        f"📜 Старые посты: {texts.history_text(d.get('past_mode'))}",
    ]
    days = _quiet(d, stats.load(project.key))
    lines.append(f"🕰 Последний пост: {_last_post(days)}" + (" 🔇" if _silent(days) else ""))
    more = (f"Правки, удаления и режим — общие для всех направлений: {SCREENS['mng'].title}; "
            f"старые посты — {REPLAY}. Последний пост — по подсчётам зеркала: пока оно остановлено, "
            f"источник тоже выглядит молчащим.{_later(d, names)}")
    if own := own_settings(d, info.data):
        lines.append(f"✳️ У этого направления в файле настроек свои: {', '.join(own)}.")
    titles = {"dir_delay": f"{title('dir_delay')}: " + ("по умолчанию" if delay is None else f"{delay} с"),
              "dir_footer": f"{title('dir_footer')}: {footer_text(d)}",
              **{kind: f"{title(kind)}: {len(d.get(side) or [])}" for kind, side in SIDES.items()}}
    await show(message, edit, "dir", project, body="\n".join(lines), more=more, note=note,
               titles=titles, writable=info.writable, i=nav.i, pg=nav.pg, h=configedit.fingerprint(d))


async def _tapped(callback: CallbackQuery, project: Project, cb: ActCB) -> Optional[Any]:
    """The tapped direction; None after saying the list changed under the button."""
    d = direction(project, cb.i, cb.h)
    if d is None:
        await stale_tap(callback, texts.config_error("stale"))
    return d


@on_action(router, "dir_del")
async def on_delete(callback: CallbackQuery, callback_data: ActCB, project: Project, state: FSMContext) -> None:
    cb = callback_data
    if (d := await _tapped(callback, project, cb)) is None:
        return
    names = load_chat_names(project.key)
    await ask_confirm(
        callback, state,
        f"{head(title('dir_del'))} направление № {cb.i + 1}?\n\n📨 Откуда: {texts.refs(d.get('from') or [], names)}\n"
        f"🎯 Куда: {texts.refs(d.get('to') or [], names)}\n\nУже скопированные посты останутся в ваших каналах, "
        f"но их правки и удаления больше не будут повторяться. Прошлую версию настроек можно вернуть: "
        f"{title('cfg_undo')}.",
        "dir_del", _card(project, cb.i, cb.pg), yes=YES_DELETE, p=project.key, i=cb.i, h=cb.h, pg=cb.pg,
    )


@confirmed("dir_del")
async def do_delete(callback: CallbackQuery, action: dict, project: Project, store: ConfigStore, deps: dict,
                    **_) -> None:
    await callback.answer()
    await save(message_of(callback), True, project,
               lambda p: store.update(p, lambda cfg: configedit.delete_direction(cfg, action["i"], action["h"])),
               _list(project, action["pg"]), deps)


# ── ⏱ Пауза между отправками ────────────────────────────────────────────────

DELAY_ASK = ("Сколько секунд ждать между отправками постов в этом направлении.\n\n"
             "Пришлите число от 0 до 60, например <code>1.5</code>. Пауза помогает, если Telegram ограничивает "
             "частую отправку. Обычно менять не нужно.\n\n"
             "<code>-</code> — вернуть значение по умолчанию.")


@on_action(router, "dir_delay")
async def on_delay(callback: CallbackQuery, callback_data: ActCB, project: Project, state: FSMContext) -> None:
    cb = callback_data
    if (d := await _tapped(callback, project, cb)) is None:
        return
    current = "по умолчанию" if d.get("send_delay") is None else f"{esc(d['send_delay'])} с"
    await start_form(
        callback, state, Input.value,
        f"{head(title('dir_delay'))} — направление № {cb.i + 1}, сейчас: {current}.\n\n{DELAY_ASK}",
        _card(project, cb.i, cb.pg),
        data={"kind": "dir_delay", "p": project.key, "i": cb.i, "h": cb.h, "pg": cb.pg},
    )


@input_kind("dir_delay")
async def set_delay(message: Message, state: FSMContext, raw: str, data: dict, project: Project,
                    store: ConfigStore, deps: dict, **_) -> None:
    delay = None if raw == configparse.CLEAR else configparse.parse_delay(raw)
    await leave_form(message.chat.id, state)
    await save(message, False, project,
               lambda p: store.update(p, lambda cfg: configedit.set_direction_value(
                   cfg, data["i"], data["h"], "send_delay", delay)),
               _card(project, data["i"], data["pg"]), deps)


# ── 📎 Подвал: the direction's own footer ──────────────────────────────────

FOOTER_ASK = ("Свой подвал этого направления — вместо подвала проекта.\n\n"
              "Пришлите текст подвала. Ссылки делайте как в обычном сообщении Telegram или так: "
              "<code>[OTC](https://t.me/otc)</code>.\n\n"
              f"<code>{configparse.NO_FOOTER}</code> — без подвала в этом направлении.\n"
              f"<code>{configparse.CLEAR}</code> — как в проекте.")


def footer_text(d: Any) -> str:
    if "footer" not in d:
        return "как в проекте"
    return "свой" if d["footer"] else "нет"


@on_action(router, "dir_footer")
async def on_footer(callback: CallbackQuery, callback_data: ActCB, project: Project, state: FSMContext) -> None:
    cb = callback_data
    if (d := await _tapped(callback, project, cb)) is None:
        return
    if d.get("mode", status.project_info(project).data.get("mode", "copy")) == "forward":
        await callback.answer(texts.FOOTER_FORWARD, show_alert=True)  # config.py refuses its footer
        return
    current = f"<code>{esc(d['footer'])}</code>" if d.get("footer") else footer_text(d)
    await start_form(
        callback, state, Input.value,
        f"{head(title('dir_footer'))} — направление № {cb.i + 1}, сейчас: {current}.\n\n{FOOTER_ASK}",
        _card(project, cb.i, cb.pg),
        data={"kind": "dir_footer", "p": project.key, "i": cb.i, "h": cb.h, "pg": cb.pg},
    )


@input_kind("dir_footer")
async def set_footer(message: Message, state: FSMContext, raw: str, data: dict, project: Project,
                     store: ConfigStore, deps: dict, **_) -> None:
    footer: Optional[str]
    if raw == configparse.CLEAR:
        footer = None  # the project's
    elif raw == configparse.NO_FOOTER:
        footer = ""
    else:
        footer = configparse.parse_footer(message.text or "", message.entities)
    await leave_form(message.chat.id, state)
    await save(message, False, project,
               lambda p: store.update(p, lambda cfg: configedit.set_direction_value(
                   cfg, data["i"], data["h"], "footer", footer)),
               _card(project, data["i"], data["pg"]), deps)


# ── 📨 Откуда / 🎯 Куда: the direction's channels, one by one ───────────────

SIDES = {"dir_src": "from", "dir_dst": "to"}
REFS_ADD = {"dir_src": "Добавить источник", "dir_dst": "Добавить ваш канал"}


def _refs_form(project: Project, kind: str, index: int) -> tuple:
    """(text, keyboard) of a direction's channel list: 🗑 one, ✅ Готово (every
    change is saved at once — there's nothing to cancel)."""
    info = status.project_info(project)
    d, names = info.directions[index], info.names
    current = list(d.get(SIDES[kind]) or [])
    lines = [f"{head(title(kind))} — направление № {index + 1}:"]
    lines += [f"{n + 1}. {texts.chat(r, names)}" for n, r in enumerate(current)] or [texts.UNKNOWN]
    lines.append(f"\n➕ <b>{REFS_ADD[kind]}</b>\n{CHAT_HOW}")
    lines.append(f"\n{ROW_REMOVE} <b>Убрать</b> — нажмите кнопку с названием канала.")
    lines.append(f"\n<i>Изменения сохраняются сразу. Закончили — {TITLES['done']}.</i>")
    if texts.any_unnamed(current, names):
        lines.append(texts.NAMES_LATER)
    options = [(f"{ROW_REMOVE} {texts.chat_plain(r, names, 40)}", f"x{configparse.ref_str(r)}") for r in current]
    options.append((TITLES["done"], "done"))
    return "\n".join(lines), pick_kb(choice_kb("refs", options))


@on_action(router, "dir_src", "dir_dst")
async def on_refs(callback: CallbackQuery, callback_data: ActCB, project: Project, state: FSMContext) -> None:
    cb = callback_data
    if await _tapped(callback, project, cb) is None:
        return
    text, kb = _refs_form(project, cb.a, cb.i)
    await callback.answer()
    await leave_form(callback.from_user.id, state)
    await state.set_state(Input.value)
    # in the card's place: ✅ Готово puts the card back there
    await state.update_data(origin=_card(project, cb.i, cb.pg).pack(), kind=cb.a, p=project.key, i=cb.i,
                            h=cb.h, pg=cb.pg, prompt=message_of(callback).message_id, chat=True)
    await message_of(callback).edit_text(text, reply_markup=kb)


async def _save_refs(message: Message, edit: bool, state: FSMContext, data: dict, project: Project,
                     refs: list, store: ConfigStore, deps: dict, done: str) -> None:
    """The direction's list replaced by ``refs``; the list shown again, still
    open, ``done`` on top (how to apply it is said once, at ✅ Готово)."""

    async def reopen(target: Message, _note: str) -> None:
        d = direction(project, data["i"])
        if d is None:
            await end_form(target, state, texts.config_error("stale"), edit=True)
            return
        # a typed channel: the list is shown anew below — the one above loses its buttons (DropStalePrompt)
        await state.update_data(h=configedit.fingerprint(d), changed=True, prompt=target.message_id)
        text, kb = _refs_form(project, data["kind"], data["i"])
        await target.edit_text(f"{done}\n\n{text}", reply_markup=kb)

    side = SIDES[data["kind"]]
    ok = await save(
        message, edit, project,
        lambda p: store.update(p, lambda cfg: configedit.set_direction_refs(cfg, data["i"], data["h"], side, refs)),
        reopen, deps, back=_card(project, data["i"], data["pg"]),
    )
    if not ok:
        await leave_form(message.chat.id, state)


def _current(d: Any, kind: str) -> list:
    return [configparse.ref_str(r) for r in d.get(SIDES[kind]) or []]


@input_kind("dir_src")
@input_kind("dir_dst")
async def add_refs(message: Message, state: FSMContext, raw: str, data: dict, project: Project,
                   store: ConfigStore, deps: dict, **_) -> None:
    new = configparse.parse_chat_refs(raw)
    d = direction(project, data["i"], data["h"])
    if d is None:
        await end_form(message, state, texts.config_error("stale"))
        return
    current = _current(d, data["kind"])
    added = [r for r in new if r not in current]
    if not added:
        await message.answer(f"Этот канал уже в списке. {texts.SEND_AGAIN}")
        return
    await _save_refs(message, False, state, data, project, current + added, store, deps,
                     f"✅ Добавлено: {texts.refs(added, load_chat_names(project.key))}.")


@router.callback_query(Input.value, ChoiceCB.filter(F.scope == "refs"))
async def on_refs_pick(callback: CallbackQuery, callback_data: ChoiceCB, state: FSMContext,
                       store: ConfigStore, deps: dict) -> None:
    data = await state.get_data()
    if data.get("kind") not in SIDES:
        await stale_tap(callback)
        return
    if (project := await project_of(callback, data["p"])) is None:
        return
    if callback_data.value == "done":
        await callback.answer()
        await leave_form(callback.from_user.id, state)
        note = await saved_note(project, deps) if data.get("changed") else ""
        await open_screen(_card(project, data["i"], data["pg"]), message_of(callback), True, deps, note=note)
        return
    d = direction(project, data["i"], data["h"])
    current = _current(d, data["kind"]) if d is not None else []
    ref = callback_data.value[1:]
    if ref not in current:
        await stale_tap(callback, texts.config_error("stale"))
        return
    if len(current) == 1:
        await stale_tap(callback, texts.config_error("no_refs"))
        return
    await callback.answer()
    names = load_chat_names(project.key)
    await _save_refs(message_of(callback), True, state, data, project, [r for r in current if r != ref],
                     store, deps, f"✅ Убрано: {texts.chat(ref, names)}.")


# ── ➕ Добавить: source → targets → mode → history ──────────────────────────

ADD = TITLES["dir_new"]
SOURCE_ASK = f"{head(ADD)} — шаг 1 из 3.\n\n<b>Откуда</b> копировать посты? Укажите канал-источник.\n\n{CHAT_HOW}"
ADD_HISTORY = [(TITLES["hist_none"], "hist_none"), (TITLES["hist_full"], "hist_full")]


def _typed_or_forwarded(message: Message, key: str) -> str:
    project = status.find(key)
    return (remember_chat(project, message) if project else None) or (message.text or "")


@on_action(router, "dir_add")
async def on_add(callback: CallbackQuery, project: Project, state: FSMContext) -> None:
    await start_form(callback, state, AddDirection.source, SOURCE_ASK, _list(project), chat=True,
                     data={"p": project.key})


@router.message(AddDirection.source)
async def on_add_source(message: Message, state: FSMContext) -> None:
    key = (await state.get_data())["p"]
    try:
        source = configparse.normalize_chat_ref(_typed_or_forwarded(message, key))
    except ConfigError as e:
        await retry(message, e)
        return
    await ask(message, state, AddDirection.targets,
              f"{head(ADD)} — шаг 2 из 3.\nОткуда: {texts.refs([source], load_chat_names(key))}\n\n"
              f"<b>Куда</b> копировать? Укажите ваш канал.\n\n{CHAT_HOW}\n\n"
              "<i>Можно несколько: присылайте по одному или ID через запятую.</i>", pick_kb(),
              source=source, targets=[])


@router.message(AddDirection.targets)
async def on_add_targets(message: Message, state: FSMContext) -> None:
    data = await state.get_data()
    try:
        new = configparse.parse_chat_refs(_typed_or_forwarded(message, data["p"]))
    except ConfigError as e:
        await retry(message, e)
        return
    targets = data.get("targets", []) + [t for t in new if t not in data.get("targets", [])]
    names = load_chat_names(data["p"])
    await ask(message, state, AddDirection.targets,
              f"{head(ADD)} — шаг 2 из 3.\n{texts.refs([data['source']], names)} → "
              f"{texts.refs(targets, names)}\n\n"
              f"Добавьте ещё канал так же или нажмите {head(TITLES['done'])}, если других нет.",
              pick_kb(choice_kb("add_targets", [(TITLES["done"], "done")])), targets=targets)


@router.callback_query(AddDirection.targets, ChoiceCB.filter(F.scope == "add_targets"))
async def on_add_targets_done(callback: CallbackQuery, state: FSMContext) -> None:
    data = await state.get_data()
    if not data.get("targets"):
        await stale_tap(callback)
        return
    await callback.answer()
    await state.set_state(AddDirection.choice)
    project = status.find(data["p"])
    info = status.project_info(project) if project else None
    names = info.names if info else {}
    usual = ""
    if info and (kinds := {str(configedit.history_of(d)) for d in info.directions}) and len(kinds) == 1:
        usual = f"\nУ остальных направлений сейчас: {texts.history_text(info.directions[0].get('past_mode'))}."
    await message_of(callback).edit_text(
        f"{head(ADD)} — шаг 3 из 3.\n{texts.refs([data['source']], names)} → {texts.refs(data['targets'], names)}\n\n"
        f"Копировать ли и старые посты — те, что вышли в источнике раньше?{usual}\n\n"
        f"<i>Само копирование старых постов запускается в {head(REPLAY)}; там же можно выбрать, сколько их "
        "копировать, — сразу для всех направлений.</i>",
        reply_markup=cancel_kb(str(AddDirection.choice.state), choice_kb("add_hist", ADD_HISTORY, widths=(2,))),
    )


@router.callback_query(AddDirection.choice, ChoiceCB.filter(F.scope == "add_hist"))
async def on_add_history(callback: CallbackQuery, callback_data: ChoiceCB, state: FSMContext,
                         store: ConfigStore, deps: dict) -> None:
    data = await state.get_data()
    if not data.get("targets"):
        await stale_tap(callback)
        return
    if (project := await project_of(callback, data["p"])) is None:
        return
    await leave_form(callback.from_user.id, state)
    await callback.answer()
    full = callback_data.value == "hist_full"
    check = f"\n👉 Проверьте, что у аккаунта есть доступ к новым каналам: {esc(menu_path('ca_dry'))}."
    await save(
        message_of(callback), True, project,
        lambda p: store.update(p, lambda cfg: configedit.add_direction(
            cfg, [data["source"]], data["targets"], str(cfg.get("mode", "copy")), full)),
        _list(project, -1), deps,  # the last page: the new one
        outcome=lambda done: done + check,
    )
