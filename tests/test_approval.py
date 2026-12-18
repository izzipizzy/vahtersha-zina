import asyncio
import itertools
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.methods import (EditMessageText, EditMessageCaption, GetChat, GetChatMember,
                             GetChatAdministrators, SendMessage)
from aiogram.types import Update
from tests.test_flow import FakeSession, GROUP, CHANNEL, ADMIN, USER
from zina import approval


class Session(FakeSession):
    owner = ADMIN
    edit = True

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetChat):
            assert method.chat_id == GROUP
            return SimpleNamespace(linked_chat_id=CHANNEL)
        if isinstance(method, GetChatAdministrators):
            return [SimpleNamespace(status='creator', user=SimpleNamespace(id=self.owner))]
        if isinstance(method, GetChatMember):
            assert method.chat_id == CHANNEL
            return SimpleNamespace(status='creator' if method.user_id == self.owner else 'administrator',
                                   can_edit_messages=self.edit)
        return await super().make_request(bot, method, timeout)


class ReviewTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.session = Session()
        self.bot = Bot('42:TEST', session=self.session)
        self.a = approval.Approvals(':memory:')
        self.addCleanup(self.a.db.close)
        self.dp = Dispatcher(approvals=self.a, group_id=GROUP)
        self.dp.include_router(approval.router)
        self.addCleanup(setattr, approval.router, '_parent_router', None)
        self.ids = itertools.count(100)
        self.a.save(CHANNEL, ADMIN, 'Основная', 'Первый текст')

    async def feed(self, **event):
        update = Update.model_validate(dict(update_id=next(self.ids), **event))
        await self.dp.feed_update(self.bot, update)

    async def post(self, mid=111, edited=False, channel=CHANNEL, **extra):
        p = dict(message_id=mid, date=1000, chat=dict(id=channel, type='channel', title='Канал'), **extra)
        if not extra:
            p['text'] = 'Новый пост'
        await self.feed(**{'edited_channel_post' if edited else 'channel_post': p})

    async def dm(self, text, uid=ADMIN):
        await self.feed(message={'message_id': next(self.ids), 'date': 1000, 'text': text,
                                 'chat': {'id': uid, 'type': 'private'},
                                 'from': {'id': uid, 'first_name': 'Admin', 'is_bot': False}})

    async def click(self, data, uid=ADMIN):
        await self.feed(callback_query={'id': str(next(self.ids)), 'data': data, 'chat_instance': 'x',
            'from': {'id': uid, 'first_name': 'Admin', 'is_bot': False},
            'message': {'message_id': 77, 'date': 1000, 'chat': {'id': uid, 'type': 'private'}}})

    def edits(self):
        return [m for m in self.session.of(EditMessageText) if m.chat_id == CHANNEL]

    def key(self, row=0, column=0):
        return self.session.of(SendMessage)[-1].reply_markup.inline_keyboard[row][column].callback_data

    async def linked_post(self, **kw):
        first = 'example.org/article'
        self.second = 'https://other.example/watch?v=12&lang=ru'
        await self.post(text=f'🔥 {first} Видео {first}', entities=[
            dict(type='url', offset=3, length=len(first)),
            dict(type='text_link', offset=4 + len(first), length=5, url=self.second),
            dict(type='url', offset=10 + len(first), length=len(first)),
        ], **kw)

    def control(self, op, code=None):
        methods = [m for m in self.session.calls if isinstance(m, (SendMessage, EditMessageText))
                   and m.chat_id == ADMIN and m.reply_markup]
        for row in methods[-1].reply_markup.inline_keyboard:
            for b in row:
                if b.callback_data.startswith('s:' + op + ':') and (code is None or b.callback_data.endswith(':' + code)):
                    return b.callback_data
        self.fail(f'No control {op}/{code}')

    async def test_choose_hidden_link_before_one_channel_edit(self):
        await self.linked_post()
        dm = self.session.of(SendMessage)[-1]
        self.assertEqual(dm.link_preview_options.url, 'https://example.org/article')
        self.assertEqual(len([b for r in dm.reply_markup.inline_keyboard for b in r if ':u' in b.callback_data]), 2)
        for code in ('u1', 'large', 'above'):
            await self.click(self.control('link', code))
        self.assertFalse(self.edits())
        preview = self.session.of(EditMessageText)[-1]
        self.assertEqual(preview.link_preview_options.url, self.second)
        self.assertTrue(preview.link_preview_options.show_above_text)
        self.assertTrue(preview.link_preview_options.prefer_large_media)
        self.assertIsNone(preview.disable_web_page_preview)
        await self.click(self.control('once'))
        await self.dm('Другая подпись')
        await self.click(self.control('apply'))
        edit, = self.edits()
        self.assertIn('Другая подпись', edit.text)
        self.assertEqual(edit.link_preview_options, preview.link_preview_options)
        self.assertIsNone(edit.disable_web_page_preview)

    async def test_reset_existing_preview_after_template_switch(self):
        self.a.save(CHANNEL, ADMIN, 'Вторая', 'Второй текст')
        await self.linked_post(link_preview_options={'url': 'https://other.example/watch?v=12&lang=ru',
                                                    'prefer_small_media': True, 'show_above_text': True})
        for code in ('u0', 'below', 'large'):
            await self.click(self.control('link', code))
        await self.click(self.control('pick'))
        await self.click(self.key(1))
        selected = self.session.of(SendMessage)[-1].link_preview_options
        self.assertTrue(selected.prefer_large_media)
        self.assertFalse(selected.show_above_text)
        await self.click(self.control('link', 'keep'))
        await self.click(self.control('apply'))
        opts = self.edits()[0].link_preview_options
        self.assertEqual(opts.url, self.second)
        self.assertTrue(opts.prefer_small_media)
        self.assertTrue(opts.show_above_text)
        self.assertFalse(opts.prefer_large_media)

    async def test_invalid_or_non_owner_choice_and_disable(self):
        await self.linked_post()
        data = self.control('link', 'u1')
        await self.click(data, USER)
        await self.click(data[:-1] + '999')
        self.assertFalse(self.session.of(EditMessageText))
        await self.click(self.control('link', 'off'))
        await self.click(self.control('apply'))
        self.assertTrue(self.edits()[0].link_preview_options.is_disabled)

    async def test_disabled_stays_disabled(self):
        await self.linked_post(link_preview_options={'is_disabled': True})
        await self.click(self.control('apply'))
        self.assertTrue(self.edits()[0].link_preview_options.is_disabled)

    async def test_paginated_links_keep_short_callback_data(self):
        urls = ['https://example.org/' + str(i) + 'x'*100 for i in range(7)]
        await self.post(text='a b c d e f g', entities=[dict(type='text_link', offset=2*i, length=1, url=url)
                                                        for i, url in enumerate(urls)])
        await self.click(self.control('link', 'p1'))
        key = self.control('link', 'u6')
        self.assertLessEqual(len(key.encode()), 64)
        await self.click(key)
        await self.click(self.control('apply'))
        self.assertEqual(self.edits()[0].link_preview_options.url, urls[-1])

    async def test_only_creator_can_confirm_once(self):
        await self.post()
        self.assertEqual(self.session.of(SendMessage)[0].chat_id, ADMIN)
        confirm = self.key()
        await self.click(confirm, USER)
        self.assertFalse(self.edits())
        await asyncio.gather(self.click(confirm), self.click(confirm))
        self.assertEqual([x.text for x in self.edits()], ['Новый пост\n\nПервый текст'])

    async def test_choose_and_once_invalidate_old_preview(self):
        self.a.save(CHANNEL, ADMIN, 'Другая', 'Второй текст')
        await self.post()
        old = self.key()
        await self.click(self.key(1))
        await self.click(self.key(1))
        self.assertIn('Второй текст', self.session.of(SendMessage)[-1].text)
        await self.click(self.key(1, 1))
        await self.dm('Разовый текст')
        confirm = self.key()
        await self.click(old)
        self.assertFalse(self.edits())
        await self.click(confirm)
        self.assertEqual(self.edits()[0].text, 'Новый пост\n\nРазовый текст')
        self.assertEqual(self.a.templates(CHANNEL, ADMIN)[0][2], 'Первый текст')

    async def test_edit_or_skip_cancels(self):
        await self.post()
        old = self.key()
        await self.post(edited=True)
        await self.click(old)
        await self.post(112)
        old = self.key()
        await self.click(self.key(2))
        await self.click(old)
        self.assertFalse(self.edits())

    async def test_template_lifecycle(self):
        await self.dm('/poster')
        await self.click(self.key(1))
        await self.dm('Блог')
        await self.dm('Читайте блог')
        await self.click(self.key(1))
        await self.click(self.key(0, 1))
        await self.click(self.key())
        await self.click(self.key())
        await self.dm('Новый текст')
        self.assertEqual(self.a.templates(CHANNEL, ADMIN)[0][1:], ('Блог', 'Новый текст'))
        await self.click(self.key())
        await self.click(self.key(1))
        self.assertEqual(len(self.a.templates(CHANNEL, ADMIN)), 1)

    async def test_rights_and_channel(self):
        await self.post(channel=-700)
        self.assertFalse(self.session.of(SendMessage))
        await self.post()
        confirm = self.key()
        self.session.edit = False
        await self.click(confirm)
        self.session.edit = True
        self.session.owner = USER
        await self.click(confirm)
        await self.click(confirm, USER)
        self.assertFalse(self.edits())

    async def test_album_one_caption(self):
        media = dict(media_group_id='a', photo=[dict(file_id='photo', file_unique_id='x', width=1, height=2)])
        with patch.object(approval.poster, 'ALBUM_WAIT', 0.02):
            await asyncio.gather(self.post(**media), self.post(112, caption='Фото', **media))
        self.assertEqual(len(self.session.of(SendMessage)), 1)
        self.assertFalse(self.session.of(EditMessageCaption))
        await self.click(self.key())
        edit, = self.session.of(EditMessageCaption)
        self.assertEqual((edit.message_id, edit.caption), (112, 'Фото\n\nПервый текст'))
