"""Private rating dashboard, report queue and Telegram update routing."""

import asyncio
import json
import logging
import secrets
import time
from dataclasses import dataclass

from aiogram import F, Router
from aiogram.enums import ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, MessageReactionUpdated, Update

from .ratings import DAY, WEEK, dates, monday
from .storage import Storage

router = Router(name='rating')
PRIVATE = F.chat.type == ChatType.PRIVATE
log = logging.getLogger('zina.rating')
DAYS = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')
PERIODS = {'week': 'Эта неделя', 'prev': 'Прошлая неделя', 'month': 'Этот месяц', 'all': 'За всё время'}
EXPIRED = 'Черновик устарел или уже обработан. Откройте /rating.'
DENIED = 'Для управления рейтингом нужны права владельца связанного канала.'


class Editing(StatesGroup):
    report = State()


@router.message_reaction()
async def reaction(event: MessageReactionUpdated, event_update: Update, store: Storage, group_id: int):
    if event.chat.id != group_id or not event.user or event.user.is_bot or event.actor_chat:
        return
    # Polling dispatches a batch concurrently. A comment may still be waiting
    # for Telegram's admin lookup or for the post-captcha copy to be returned.
    ratings = store.ratings
    if not ratings.known(group_id, event.message_id):
        await asyncio.sleep(1)
    ratings.reaction(event, event_update.update_id)


def keys(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text=label, callback_data='r:' + data) for label, data in row] for row in rows])


def one(label, action):
    return [(label, action)]


BACK = one('К рейтингу', 'home')


@dataclass(frozen=True)
class Access:
    owner: int
    channel: int | None
    admins: frozenset


async def access(bot, gid):
    group = await bot.get_chat(gid)
    admins = await bot.get_chat_administrators(gid)
    channel = group.linked_chat_id
    try:
        people = await bot.get_chat_administrators(channel) if channel else admins
    except (TelegramBadRequest, TelegramForbiddenError):
        # Never grant a group admin the linked channel owner's privileges.
        people = []
    owner = next((p.user.id for p in people if p.status == 'creator'), 0)
    return Access(owner, channel, frozenset(p.user.id for p in admins))


async def member(bot, gid, uid):
    try:
        m = await bot.get_chat_member(gid, uid)
        return m.status in ('creator', 'administrator', 'member') or getattr(m, 'is_member', False)
    except TelegramAPIError:
        return False


def render(result, board, previous, cfg, gid, title):
    positions = {uid: i for i, (uid, _) in enumerate(previous, 1)}
    lines = ['🏆 ' + title, '']
    for i, (uid, points) in enumerate(board, 1):
        badge = ['🥇', '🥈', '🥉'][i-1] if i <= 3 else f'{i}.'
        move = ''
        if cfg['moves'] and previous:
            delta = positions.get(uid, i) - i
            move = '  новый' if uid not in positions else ('  →' if not delta else f'  {"↑" if delta > 0 else "↓"}{abs(delta)}')
        lines.append(f'{badge} {result.names[uid]} — {points}{move}')
    if cfg['best'] and str(gid).startswith('-100'):
        posts = [key for key in result.posts if key[0] in dict(board)]
        if posts:
            uid, mid = max(posts, key=result.posts.get)
            lines.extend(['', f'🔥 Комментарий недели · {result.names[uid]}', f'https://t.me/c/{str(gid)[4:]}/{mid}'])
    if cfg['stats']:
        lines.extend(['', f'Участников: {len(result.comments)} · Комментариев: {result.comments.total()}',
                      f'Зачтено реакций: {result.votes.total()}'])
    return '\n'.join(lines)


def weekly(ratings, gid, week, admins):
    cfg = ratings.config(gid)
    result = ratings.results(gid, week, week + WEEK, admins)
    board = result.table(cfg['limit'])
    previous = ratings.previous(gid, week)
    if not result.comments:
        return None, 'Не было комментариев.'
    if not result.points:
        return None, 'Не было зачтённых реакций.'
    if len(board) < cfg['minimum']:
        return None, f"Недостаточно участников: {len(board)} из {cfg['minimum']}."
    if board == previous:
        return None, 'Места и баллы совпали с последним опубликованным топом.'
    title = 'Комментаторы недели\n' + dates(week, week + WEEK)
    return board, render(result, board, previous, cfg, gid, title)


def destination(report):
    return 'в группе' if report['dest'] == report['gid'] else 'в канале'


def draft_view(report, mode='draft'):
    token = report['version']
    if mode == 'actions':
        rows = [ [('Редактировать', 'edit:' + token), ('Пересчитать', 'recalc:' + token)],
                 [('Отложить на час', 'later:' + token), ('Пропустить неделю', 'skip:' + token)],
                 one('К черновику', 'draft') ]
    elif mode == 'confirm':
        rows = [one('Да, опубликовать ' + destination(report), 'send:' + token), one('Назад', 'draft')]
    else:
        rows = [one('Опубликовать ' + destination(report), 'confirm:' + token),
                one('Изменить или отложить', 'actions:' + token), BACK]
    return report['body'], keys(*rows)


async def show(message, text, markup=None):
    return await message.answer(text, reply_markup=markup, parse_mode=None, disable_web_page_preview=True)


def new_version():
    return secrets.token_hex(10)


class Reports:
    def __init__(self, bot, gid, ratings):
        self.bot, self.gid, self.r = bot, gid, ratings
        self.lock = asyncio.Lock()
        self.checked = None

    def generate(self, ctx, week, manual=False):
        cfg = self.r.config(self.gid)
        if not cfg['enabled'] or not cfg['weekly']:
            return None, 'Сбор или еженедельные отчёты выключены.'
        dest = ctx.channel if cfg['channel'] else self.gid
        if not dest or not ctx.owner:
            return None, 'Проверьте связанный канал и права бота.'
        board, text = weekly(self.r, self.gid, week, ctx.admins)
        if not board:
            if manual:
                with self.r.db:
                    self.r.invalidate(self.gid)
            return None, text
        if not self.r.save_draft(self.gid, week, board, text, new_version(), dest, ctx.owner):
            return None, 'Эта неделя уже закрыта.'
        return self.r.report(self.gid, week), ''

    async def tick(self, now):
        async with self.lock:
            gid, r = self.gid, self.r
            week = monday(now) - WEEK
            cfg = r.config(gid)
            if not cfg['enabled'] or not cfg['weekly']:
                return
            report = r.report(gid, week)
            if report:
                if report['status'] != 'later' or now < report['due']:
                    return
            elif now < week + WEEK + cfg['weekday'] * DAY + cfg['hour'] * 3600:
                return
            elif self.checked == (week, cfg):
                return
            elif not r.db.execute('SELECT 1 FROM rating_messages WHERE gid=? AND ts>=? AND ts<? LIMIT 1',
                                  (gid, week, week + WEEK)).fetchone():
                return
            ctx = await access(self.bot, gid)
            if not ctx.owner:
                return
            if report:
                if report['owner'] != ctx.owner or report['dest'] not in (gid, ctx.channel):
                    return
                r.save_draft(gid, week, json.loads(report['board']), report['body'], new_version(),
                             report['dest'], ctx.owner)
                report = r.report(gid, week)
            else:
                report, reason = self.generate(ctx, week)
                if not report:
                    self.checked = (week, cfg)
                    return
            text, markup = draft_view(report)
            try:
                await self.bot.send_message(ctx.owner, text, reply_markup=markup, parse_mode=None,
                                            disable_web_page_preview=True)
            except TelegramAPIError:
                # A failed private delivery must never fall back to a public chat.
                r.transition(report, 'later', due=now + 3600)

    async def run(self):
        while True:
            await asyncio.sleep(60)
            try:
                await self.tick(int(time.time()))
            except Exception as exc:
                log.warning('Ошибка планировщика рейтинга: %s', type(exc).__name__)

    async def publish(self, report, ctx):
        gid = self.gid
        cfg = self.r.config(gid)
        if (not cfg['enabled'] or not cfg['weekly'] or not report['version'].startswith('c')
                or len(report['version']) != 21 or report['status'] != 'draft'
                or report['owner'] != ctx.owner or report['gid'] != gid
                or report['week'] != monday(time.time()) - WEEK
                or report['dest'] != (ctx.channel if cfg['channel'] else gid)):
            return EXPIRED
        board, _ = weekly(self.r, gid, report['week'], ctx.admins)
        if not board or board != json.loads(report['board']):
            return 'Рейтинг изменился. Пересчитайте черновик и подтвердите заново.'
        if report['dest'] != gid:
            me = await self.bot.get_chat_member(report['dest'], self.bot.id)
            if not getattr(me, 'can_post_messages', False):
                return 'Нет права публикации в канале. Выберите группу в настройках.'
        # Claim before Telegram I/O. Never automatically retry a send with unknown outcome.
        if not self.r.transition(report, 'sending'):
            return EXPIRED
        try:
            sent = await self.bot.send_message(report['dest'], report['body'], parse_mode=None,
                                               disable_web_page_preview=True)
        except (TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter):
            # Definite rejection: require a fresh confirmation for a manual retry.
            self.r.transition({**report, 'status': 'sending'}, 'draft')
            self.r.save_draft(gid, report['week'], board, report['body'], new_version(),
                              report['dest'], ctx.owner)
            return 'Telegram отклонил публикацию. Проверьте права и откройте черновик заново через /rating.'
        except TelegramAPIError:
            return 'Доставка не подтверждена. Проверьте чат. Повторная отправка заблокирована.'
        self.r.transition({**report, 'status': 'sending'}, 'published', sent_id=sent.message_id)
        return 'Опубликовано ' + destination(report) + '.'
