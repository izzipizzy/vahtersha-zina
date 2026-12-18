"""Owner-only signature review. No automatic edits or publication permissions."""

import asyncio
import html
import secrets
import sqlite3
import time
from dataclasses import dataclass, replace

from aiogram import Bot, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup, Message

from . import link_preview, poster

router = Router(name='approval')
PRIVATE = F.chat.type == ChatType.PRIVATE
EXPIRED = 'Предложение устарело или уже обработано.'
DENIED = 'Нужны права владельца связанного канала. Добавьте бота в канал администратором с правом редактировать сообщения.'


class Input(StatesGroup):
    name = State()
    signature = State()


@dataclass
class Review:
    post: Message
    signature: str
    name: str
    expires: float
    owner: int
    choice: link_preview.Choice = link_preview.Choice()


class Approvals:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.execute('''CREATE TABLE IF NOT EXISTS signatures(
            id INTEGER PRIMARY KEY AUTOINCREMENT, channel INTEGER NOT NULL,
            owner INTEGER NOT NULL, name TEXT NOT NULL, body TEXT NOT NULL,
            preferred INTEGER NOT NULL DEFAULT 0, UNIQUE(channel, owner, name))''')
        self.pending = {}
        self.albums = {}
        self.lock = asyncio.Lock()

    def templates(self, channel, owner):
        return self.db.execute('SELECT id,name,body FROM signatures WHERE channel=? AND owner=? '
                               'ORDER BY preferred DESC,id', (channel, owner)).fetchall()

    def save(self, channel, owner, name, body):
        with self.db:
            self.db.execute('INSERT INTO signatures(channel,owner,name,body) VALUES(?,?,?,?) '
                            'ON CONFLICT(channel,owner,name) DO UPDATE SET body=excluded.body',
                            (channel, owner, name, body))

    def select(self, channel, owner, key, delete=False):
        with self.db:
            if delete:
                self.db.execute('DELETE FROM signatures WHERE id=? AND channel=? AND owner=?',
                                (key, channel, owner))
            else:
                self.db.execute('UPDATE signatures SET preferred=(id=?) WHERE channel=? AND owner=?',
                                (key, channel, owner))

    def expire(self, post=None):
        for token, item in list(self.pending.items()):
            same = post and (item.post.chat.id, item.post.message_id) == (post.chat.id, post.message_id)
            if same or item.expires <= time.monotonic():
                del self.pending[token]


async def access(bot, group_id, user_id=None, channel=None):
    """Never take an owner or channel from callback data."""
    try:
        linked = (await bot.get_chat(group_id)).linked_chat_id
        if not linked or (channel is not None and channel != linked):
            return None
        me = await bot.get_chat_member(linked, bot.id)
        if me.status != ChatMemberStatus.ADMINISTRATOR or not me.can_edit_messages:
            return None
        if user_id is not None:
            member = await bot.get_chat_member(linked, user_id)
            if member.status == ChatMemberStatus.CREATOR:
                return linked, user_id
        else:
            for member in await bot.get_chat_administrators(linked):
                if member.status == ChatMemberStatus.CREATOR:
                    return linked, member.user.id
    except TelegramAPIError:
        pass
    return None


def button(label, data):
    return InlineKeyboardButton(text=label, callback_data='s:' + data)


def keyboard(rows):
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def menu(message, approvals, scope):
    rows = []
    for i, (key, name, _) in enumerate(approvals.templates(*scope)):
        rows.append([button(('★ ' if not i else '') + name, f'view:{key}')])
    text = ('★ — основная подпись. Выберите шаблон, чтобы изменить его.' if rows else
            'Создайте первую подпись. Для каждого нового поста я спрошу подтверждение здесь.')
    rows.append([button('＋ Создать шаблон', 'new')])
    await message.answer(text, reply_markup=keyboard(rows))


@router.message(PRIVATE, Command('poster'))
async def settings(message: Message, bot: Bot, group_id: int, approvals: Approvals, state: FSMContext):
    await state.clear()
    scope = await access(bot, group_id, message.from_user.id)
    if not scope:
        return await message.answer(DENIED)
    await menu(message, approvals, scope)


def review_content(item, token):
    post = item.post
    body = post.text or post.caption or 'Медиа без подписи'
    excerpt = html.escape(body[:300] + ('…' if len(body) > 300 else ''))
    title = html.escape(post.chat.title or 'Канал')
    url = poster.post_link(post.chat, post.message_id)
    text = (f'<a href="{url}">{title} · Пост №{post.message_id}</a>\n\n{excerpt}\n\n'
            f'<b>Подпись · {html.escape(item.name)}</b>\n{item.signature}')
    urls = link_preview.links(post)
    opts = item.choice.options(post, urls)
    rows = []
    if urls:
        status = 'Без превью'
        if opts.url:
            label = html.escape(opts.url[:150] + ('…' if len(opts.url) > 150 else ''))
            status = f'<a href="{html.escape(opts.url)}">{label}</a>'
        text += f'\n\nПревью: {status}'
        rows = item.choice.rows(urls, lambda label, code: button(label, f'link:{token}:{code}'))
    confirm = '✅ Применить подпись и превью' if urls else '✅ Добавить подпись'
    rows.extend([[button(confirm, f'apply:{token}')],
                 [button('Другой шаблон', f'pick:{token}'), button('Изменить разово', f'once:{token}')],
                 [button('Пропустить', f'skip:{token}')]])
    return dict(text=text, reply_markup=keyboard(rows), link_preview_options=opts, disable_web_page_preview=None)


async def preview(bot, approvals, owner, item):
    post = item.post
    token = secrets.token_hex(10)
    await bot.send_message(owner, **review_content(item, token))
    approvals.expire(post)
    if len(approvals.pending) >= 100:
        approvals.pending.pop(next(iter(approvals.pending)))
    approvals.pending[token] = item


async def offer(bot, group_id, approvals, post):
    async with approvals.lock:
        scope = await access(bot, group_id, channel=post.chat.id)
        if not scope:
            return
        templates = approvals.templates(*scope)
        if not templates:
            return
        _, name, body = templates[0]
        if (post.text or post.caption or '').rstrip().endswith(poster.plain(body).strip()):
            return
        try:
            choice = link_preview.Choice.original(post, link_preview.links(post))
            await preview(bot, approvals, scope[1], Review(post, body, name, time.monotonic() + 86400, scope[1], choice))
        except TelegramAPIError:
            return  # the owner may have blocked the bot


@router.channel_post()
async def received(message: Message, bot: Bot, group_id: int, approvals: Approvals):
    if message.forward_origin or message.via_bot or not poster.has_body_slot(message):
        return
    if not approvals.db.execute('SELECT 1 FROM signatures WHERE channel=? LIMIT 1', (message.chat.id,)).fetchone():
        return
    if message.media_group_id:
        key = (message.chat.id, message.media_group_id)
        if key in approvals.albums:
            approvals.albums[key].append(message)
            return
        approvals.albums[key] = [message]
        await asyncio.sleep(poster.ALBUM_WAIT)
        items = approvals.albums.pop(key)
        message = min(items, key=lambda x: (not x.caption, x.message_id))
    await offer(bot, group_id, approvals, message)


@router.edited_channel_post()
async def changed(message: Message, approvals: Approvals):
    async with approvals.lock:
        approvals.expire(message)
        items = approvals.albums.get((message.chat.id, message.media_group_id), [])
        for i, item in enumerate(items):
            if item.message_id == message.message_id:
                items[i] = message
                break


async def apply(bot, item):
    post = item.post
    body, fits = poster.signed_body(post, item.signature)
    if not fits:
        return 'Подпись не помещается. Сократите её через «Изменить разово».'
    if body == poster.body_html(post):
        return 'Такая подпись уже есть в посте.'
    options = dict(chat_id=post.chat.id, message_id=post.message_id, reply_markup=post.reply_markup)
    if post.text:
        opts = item.choice.options(post, link_preview.links(post))
        await bot.edit_message_text(text=body, link_preview_options=opts, disable_web_page_preview=None, **options)
    else:
        await bot.edit_message_caption(caption=body, show_caption_above_media=post.show_caption_above_media, **options)
    return None


@router.callback_query(F.data.startswith('s:'))
async def action(cb: CallbackQuery, bot: Bot, group_id: int, approvals: Approvals, state: FSMContext):
    msg = cb.message
    if not msg or msg.chat.type != ChatType.PRIVATE or msg.chat.id != cb.from_user.id:
        return await cb.answer()
    async with approvals.lock:
        scope = await access(bot, group_id, cb.from_user.id)
        if not scope:
            return await cb.answer(DENIED, show_alert=True)
        _, op, *args = cb.data.split(':')
        arg = args[0] if args else ''
        templates = approvals.templates(*scope)
        selected = next((t for t in templates if str(t[0]) == args[-1]), None) if args else None
        approvals.expire()
        item = approvals.pending.get(arg)
        if op in ('apply', 'skip', 'pick', 'choose', 'once', 'link'):
            if not item or (item.post.chat.id, item.owner) != scope:
                return await cb.answer(EXPIRED, show_alert=True)
        if op == 'link':
            urls = link_preview.links(item.post)
            if not urls or len(args) != 2:
                return await cb.answer(EXPIRED, show_alert=True)
            try:
                choice = item.choice.change(args[1], item.post, urls)
            except ValueError:
                return await cb.answer(EXPIRED, show_alert=True)
            if choice == item.choice:
                return await cb.answer()
            updated = replace(item, choice=choice)
            try:
                await msg.edit_text(**review_content(updated, arg))
            except TelegramAPIError:
                return await cb.answer('Не удалось обновить превью. Выберите другую ссылку или «Без превью».', show_alert=True)
            approvals.pending[arg] = updated
            return await cb.answer()
        if op in ('view', 'edit', 'default', 'delete', 'choose') and not selected:
            return await cb.answer('Шаблон удалён. Откройте /poster.', show_alert=True)
        await state.clear()
        if op == 'apply':
            try:
                error = await apply(bot, item)
            except TelegramAPIError:
                return await cb.answer('Не удалось изменить пост. Проверьте права и сам пост.', show_alert=True)
            if error:
                return await cb.answer(error, show_alert=True)
        if op in ('apply', 'skip'):
            del approvals.pending[arg]
            await cb.answer()
            result = 'Подпись добавлена' if op == 'apply' else 'Пропущен'
            return await msg.edit_text(f'{result} · пост №{item.post.message_id}')
        await cb.answer()
        if op == 'pick':
            rows = [[button(name, f'choose:{arg}:{key}')] for key, name, _ in templates]
            if not rows:
                return await msg.answer('Создайте шаблон через /poster.')
            return await msg.answer('Какую подпись добавить?', reply_markup=keyboard(rows))
        if op == 'choose':
            _, name, body = selected
            return await preview(bot, approvals, scope[1], replace(item, signature=body, name=name))
        if op == 'view':
            key, name, body = selected
            return await msg.answer(f'<b>{html.escape(name)}</b>\n\n{body}', reply_markup=keyboard([
                [button('Изменить текст', f'edit:{key}'), button('Сделать основной', f'default:{key}')],
                [button('Удалить', f'delete:{key}'), button('К шаблонам', 'menu')]]))
        if op in ('default', 'delete'):
            approvals.select(*scope, selected[0], delete=op == 'delete')
        elif op == 'new':
            if len(templates) >= 20:
                return await msg.answer('Уже есть 20 шаблонов. Удалите ненужный через /poster.')
            await state.set_state(Input.name)
            await state.update_data(channel=scope[0])
            return await msg.answer('Пришлите название шаблона (до 32 символов). Отмена: /poster')
        elif op in ('edit', 'once'):
            await state.set_state(Input.signature)
            await state.update_data(channel=scope[0], token=arg if op == 'once' else None,
                                    key=selected[0] if op == 'edit' else None)
            hint = 'Только для этого поста.' if op == 'once' else 'Изменится шаблон для будущих постов.'
            return await msg.answer(f'{hint} Пришлите новый текст подписи со ссылками. Отмена: /poster')
        await menu(msg, approvals, scope)


@router.message(PRIVATE, Input.name, F.text, ~F.text.startswith('/'))
@router.message(PRIVATE, Input.signature, F.text, ~F.text.startswith('/'))
async def save_input(message: Message, bot: Bot, group_id: int, approvals: Approvals, state: FSMContext):
    async with approvals.lock:
        scope = await access(bot, group_id, message.from_user.id)
        data = await state.get_data()
        if not scope or scope[0] != data.get('channel'):
            await state.clear()
            return await message.answer(DENIED)
        templates = approvals.templates(*scope)
        text = message.text.strip()
        if await state.get_state() == Input.name.state:
            if not text or len(text) > 32 or '\n' in text or any(n == text for _, n, _ in templates):
                return await message.answer('Нужно уникальное название в одну строку до 32 символов.')
            await state.set_state(Input.signature)
            await state.update_data(name=text)
            return await message.answer('Пришлите текст подписи со ссылками (до 500 символов).')
        if not text or len(message.text) > poster.SIGNATURE_LIMIT:
            return await message.answer('Пришлите от 1 до 500 символов.')
        body = message.html_text
        await state.clear()
        if data.get('token'):
            approvals.expire()
            item = approvals.pending.get(data['token'])
            if not item or (item.post.chat.id, item.owner) != scope:
                return await message.answer(EXPIRED)
            return await preview(bot, approvals, scope[1], replace(item, signature=body, name='Разовая'))
        name = data.get('name') or next((n for k, n, _ in templates if k == data.get('key')), None)
        if not name:
            return await message.answer(EXPIRED)
        approvals.save(*scope, name, body)
        await menu(message, approvals, scope)
