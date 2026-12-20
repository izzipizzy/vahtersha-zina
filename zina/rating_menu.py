"""Private Telegram controls. Only the owner can inspect or publish a full table."""

import json
import time

from aiogram import F
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command, CommandObject
from aiogram.fsm.context import FSMContext
from aiogram.types import CallbackQuery, Message

from .rating_bot import (BACK, DAYS, DENIED, EXPIRED, PERIODS, PRIVATE, Editing, Reports,
                         access, draft_view, keys, member, new_version, one, render, router, show)
from .ratings import WEEK, WEIGHTS, dates, monday, period, stamp

TOGGLES = {'enabled': 'Сбор статистики', 'weekly': 'Еженедельный отчёт', 'moves': 'Динамика',
           'stats': 'Итоги', 'best': 'Комментарий недели'}
COMMANDS = {'top': 'week', 'month': 'month', 'alltime': 'all', 'rating': 'home', 'me': 'me'}


def home(r, gid):
    start = stamp(r.start(gid))
    text = (f'🏆 Рейтинг комментаторов\nНачало учёта: {start:%d.%m.%Y %H:%M} МСК.\n'
            'Публикация только после вашего подтверждения.')
    periods = [(label, code) for code, label in PERIODS.items()]
    return text, keys(periods[:2], periods[2:], [('Моя статистика', 'me'), ('Архив', 'archive')],
                      one('Черновик недели', 'draft'), one('Настройки', 'settings'))


def controls(cfg):
    def toggle(key):
        return (TOGGLES[key] + (' · да' if cfg[key] else ' · нет'), 'set:' + key)

    return ('Рейтинг → Настройки\n\nПустые недели и неизменившийся топ пропускаются. '
            'Для попадания в топ нужны оценки от трёх разных людей.\n\n'
            'Публикация только после подтверждения. Изменение настроек сбрасывает открытый черновик.',
            keys([toggle('enabled')], [toggle('weekly')],
                 [(f"Мест: {cfg['limit']}", 'set:limit'), (f"Минимум: {cfg['minimum']}", 'set:minimum')],
                 [(DAYS[cfg['weekday']], 'set:weekday'), (f"{cfg['hour']:02}:00 МСК", 'set:hour')],
                 [toggle('moves'), toggle('stats')], [toggle('best')],
                 one('Куда: ' + ('канал' if cfg['channel'] else 'группа'), 'set:channel'),
                 one('Баллы за реакции', 'weights'), BACK))


def weights(cfg):
    labels = [(f"{emoji} · {cfg['weights'][emoji]}", f'weight:{i}') for i, emoji in enumerate(WEIGHTS)]
    return ('Баллы за реакции\nНажатие меняет вес от 0 до 5. Ноль отключает реакцию. '
            'Изменения применяются к расчётам за все периоды, но не меняют опубликованные отчёты.',
            keys(*[labels[i:i+2] for i in range(0, len(labels), 2)], one('Назад', 'settings')))


def personal(r, gid, uid, admins, now):
    hidden = r.hidden(gid, uid)
    lines = ['Моя статистика']
    if uid in admins:
        lines.append('Администраторы группы вне рейтинга. Ваши реакции на других учитываются.')
    else:
        for kind in ('week', 'all'):
            res = r.results(gid, *period(kind, now), admins, personal=uid)
            ranked = res.ranked()
            place = f' · место {ranked.index(uid)+1}' if uid in ranked and not hidden else ''
            lines += ['', PERIODS[kind] + place, f'Баллы: {res.points[uid]} · Комментарии: {res.comments[uid]}',
                      f'Зачтено реакций: {res.votes[uid]} от {res.voters[uid]} чел.']
        boards = [json.loads(row[0]) for row in r.db.execute(
            "SELECT board FROM rating_reports WHERE gid=? AND status='published'", (gid,))]
        wins = sum(board[0][0] == uid for board in boards if board)
        top = sum(any(x[0] == uid for x in board[:10]) for board in boards)
        lines.append(f'Побед: {wins} · В топ-10: {top}')
    if hidden:
        lines.append('\nВы скрыты из новых публичных рейтингов.')
    return '\n'.join(lines), keys(one('Как считаются баллы', 'rules'),
                                    one('Вернуться в топ' if hidden else 'Скрыть меня из топа',
                                        'visible' if hidden else 'hide'))


def summary(r, gid, kind, admins, now):
    start, end = period(kind, now)
    cfg = r.config(gid)
    result = r.results(gid, start, end, admins)
    table = result.table(cfg['limit'])
    if not table:
        return 'Пока нет участников с оценками от трёх разных людей.', keys(BACK)
    cfg.update(best=False, moves=False)
    return render(result, table, [], cfg, gid, PERIODS[kind]), keys(BACK)


async def dashboard(msg, uid, op, arg, reports, state):
    bot, r, gid = reports.bot, reports.r, reports.gid
    now = int(time.time())
    week = monday(now) - WEEK
    cfg = r.config(gid)
    if op in ('me', 'hide', 'visible', 'rules'):
        if not r.has_author(gid, uid) and not await member(bot, gid, uid):
            return await show(msg, 'Личная статистика доступна участникам группы.')
        if op == 'rules':
            values = ' · '.join(f'{k} {v}' for k, v in cfg['weights'].items())
            return await show(msg, f'{values}\n\nУчитывается самая ценная реакция человека на комментарий, '
                              'до 10 баллов одному автору в сутки. Свои и анонимные реакции не считаются. '
                              'Для места в топе нужны три разных человека. Можно скрыться из будущих топов.',
                              keys(one('К статистике', 'me')))
        if op in ('hide', 'visible') and r.hidden(gid, uid) != (op == 'hide'):
            r.hide(gid, uid, op == 'hide')
        admins = {m.user.id for m in await bot.get_chat_administrators(gid)}
        return await show(msg, *personal(r, gid, uid, admins, now))

    ctx = await access(bot, gid)
    if not ctx.owner:
        return await show(msg, 'Не удалось определить владельца. Проверьте права администратора бота в группе и связанном канале.')
    if ctx.owner != uid:
        return await show(msg, DENIED + ' Ваша статистика: /me.')
    if op in PERIODS:
        return await show(msg, *summary(r, gid, op, ctx.admins, now))
    if op == 'home':
        return await show(msg, *home(r, gid))
    if op == 'archive':
        rows = r.db.execute("SELECT week FROM rating_reports WHERE gid=? AND status='published' "
                            'ORDER BY week DESC LIMIT 12', (gid,)).fetchall()
        return await show(msg, 'Последние публикации' if rows else 'Публикаций пока нет.',
                          keys(*(one(dates(w, w+WEEK), f'past:{w}') for w, in rows), BACK))
    if op == 'past' and arg.isdigit():
        old = r.report(gid, int(arg))
        if old and old['status'] == 'published':
            return await show(msg, old['body'], keys(one('Назад', 'archive')))
    if op in ('settings', 'set'):
        if op == 'set':
            if arg in TOGGLES or arg == 'channel':
                if arg == 'channel' and not cfg[arg] and not ctx.channel:
                    return await show(msg, 'Нет связанного канала.')
                cfg[arg] = not cfg[arg]
            elif arg == 'weekday':
                cfg[arg] = (cfg[arg] + 1) % 7
            elif arg == 'hour':
                cfg[arg] = (cfg[arg] + 1) % 24
            elif arg == 'limit':
                cfg[arg] = {3: 5, 5: 10, 10: 15, 15: 3}[cfg[arg]]
                cfg['minimum'] = min(cfg['minimum'], cfg[arg])
            elif arg == 'minimum':
                cfg[arg] = cfg[arg] % cfg['limit'] + 1
            else:
                return
            r.configure(gid, **cfg)
            reports.checked = None
        return await show(msg, *controls(cfg))
    if op in ('weights', 'weight'):
        if op == 'weight' and arg in map(str, range(len(WEIGHTS))):
            key = list(WEIGHTS)[int(arg)]
            cfg['weights'][key] = (cfg['weights'][key] + 1) % 6
            r.configure(gid, weights=cfg['weights'])
            reports.checked = None
        return await show(msg, *weights(cfg))

    report = r.report(gid, week)
    if op == 'draft':
        if not report or report['status'] == 'stale':
            report, reason = reports.generate(ctx, week, manual=True)
            if not report:
                return await show(msg, 'На этой неделе без отчёта. ' + reason, keys(BACK))
        if report['status'] != 'draft':
            label = {'later': 'Отложено на час.', 'published': 'Уже опубликовано.',
                     'skipped': 'Неделя пропущена.', 'sending': 'Проверьте доставку в чат.'}
            return await show(msg, label[report['status']], keys(BACK))
    if (not report or report['status'] != 'draft' or report['owner'] != uid
            or (op != 'draft' and report['version'] != arg)):
        return await show(msg, EXPIRED, keys(BACK))
    if op == 'draft' or op == 'actions':
        return await show(msg, *draft_view(report, op))
    if op == 'confirm':
        # Only this step mints a send token. A draft button cannot be rewritten into a send.
        version = 'c' + new_version()
        r.save_draft(gid, week, json.loads(report['board']), report['body'], version, report['dest'], uid)
        return await show(msg, *draft_view(r.report(gid, week), 'confirm'))
    if op == 'send' and arg.startswith('c') and len(arg) == 21:
        return await show(msg, await reports.publish(report, ctx), keys(BACK))
    if op == 'recalc':
        report, reason = reports.generate(ctx, week, manual=True)
        if not report:
            return await show(msg, reason, keys(BACK))
        return await show(msg, *draft_view(report))
    if op == 'edit':
        await state.set_state(Editing.report)
        await state.set_data({'version': arg})
        return await show(msg, 'Пришлите весь текст одним сообщением без форматирования. Отмена: /rating')
    if op == 'later':
        r.transition(report, 'later', due=now + 3600)
        return await show(msg, 'Напомню через час, если неделя ещё не закрыта.')
    if op == 'skip':
        r.transition(report, 'skipped')
        return await show(msg, 'Неделя пропущена. В чат ничего не отправлено.')


async def dispatch(msg, uid, op, arg, reports, state):
    try:
        async with reports.lock:
            await state.clear()
            await dashboard(msg, uid, op, arg, reports, state)
    except TelegramAPIError:
        await show(msg, 'Не удалось проверить доступ или доставить ответ. Проверьте права бота.')


@router.message(PRIVATE, Command(*COMMANDS))
async def command(message: Message, command: CommandObject, reports: Reports, state: FSMContext):
    await dispatch(message, message.from_user.id, COMMANDS[command.command], '', reports, state)


@router.callback_query(F.data.startswith('r:'))
async def action(cb: CallbackQuery, reports: Reports, state: FSMContext):
    await cb.answer()
    if not cb.message or cb.message.chat.type != ChatType.PRIVATE or cb.message.chat.id != cb.from_user.id:
        return
    op, _, arg = cb.data[2:].partition(':')
    await dispatch(cb.message, cb.from_user.id, op, arg, reports, state)


@router.message(PRIVATE, Editing.report, F.text, ~F.text.startswith('/'))
async def edit(message: Message, reports: Reports, state: FSMContext):
    gid, r = reports.gid, reports.r
    async with reports.lock:
        version = (await state.get_data()).get('version')
        ctx = await access(reports.bot, gid)
        week = monday(time.time()) - WEEK
        report = r.report(gid, week)
        if (not report or report['status'] != 'draft' or report['version'] != version
                or message.from_user.id != ctx.owner or report['owner'] != ctx.owner):
            await state.clear()
            return await show(message, EXPIRED)
        if not message.text.strip() or len(message.text.encode('utf-16-le')) > 8000:
            return await show(message, 'Нужен непустой текст до 4000 символов.')
        r.save_draft(gid, week, json.loads(report['board']), message.text.strip(), new_version(),
                     report['dest'], ctx.owner)
        await state.clear()
        await show(message, *draft_view(r.report(gid, week)))
