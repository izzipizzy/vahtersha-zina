import asyncio
import unittest
from types import SimpleNamespace as Obj
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.methods import SendMessage, GetChatMember, GetChat, GetChatAdministrators
from aiogram.types import Update

from tests.test_flow import FakeSession, dm, press, ADMIN, USER, CHANNEL, GROUP, comment
from zina.__main__ import make_dispatcher
from zina.config import Config
from tests.test_ratings import Ledger, G, W, WEEK, author, message
from zina import rating_menu
from zina.rating_bot import Reports, weekly

NOW = W + WEEK + 12 * 3600


class RatingSession(FakeSession):
    owner = ADMIN
    fail = None
    can_post = False
    status = 'member'
    channel_denied = False
    failure = TelegramForbiddenError

    async def make_request(self, bot, method, timeout=None):
        if isinstance(method, GetChatAdministrators):
            if self.channel_denied and method.chat_id == CHANNEL:
                raise TelegramForbiddenError(method=method, message='no access')
            return [Obj(user=author(self.owner), status='creator')]
        if isinstance(method, GetChat):
            return Obj(linked_chat_id=CHANNEL)
        if isinstance(method, GetChatMember):
            return Obj(status=self.status, can_post_messages=self.can_post)
        if isinstance(method, SendMessage) and method.chat_id == self.fail:
            raise self.failure(method=method, message='blocked')
        return await super().make_request(bot, method, timeout)


class RatingIntegration(Ledger, unittest.IsolatedAsyncioTestCase):
    async def test_captcha_copy_real_router_and_group_filter(self):
        self.setup_db()
        session = RatingSession()
        bot = Bot('42:TEST', session=session)
        dp = make_dispatcher(bot, Config('x', 120, 15, self.path), GROUP)
        for child in dp.sub_routers:
            self.addCleanup(setattr, child, '_parent_router', None)
        self.assertIn('message_reaction', dp.resolve_used_update_types())
        await dp.feed_update(bot, comment('Первый комментарий'))
        p = dp['mem'].pending[GROUP, USER]
        await dp.feed_update(bot, press(USER, f'z:{USER}:{p.correct}', p.message_id))
        await dp.feed_update(bot, comment('Второй комментарий'))
        row = self.db.execute('SELECT mid,uid FROM rating_messages WHERE gid=? ORDER BY mid DESC', (GROUP,)).fetchall()
        self.assertIn((1001, USER), row)  # 1000 is the captcha, 1001 is the copy.
        self.assertEqual(len(row), 2)
        for i, gid in enumerate((G, GROUP)):
            event = dict(chat=dict(id=gid, type='supergroup'), message_id=1001, date=W,
                         user=dict(id=ADMIN, first_name='Admin', is_bot=False), old_reaction=[],
                         new_reaction=[dict(type='emoji', emoji='👍')])
            await dp.feed_update(bot, Update.model_validate(dict(update_id=i+1, message_reaction=event)))
        self.assertEqual(self.r.results(GROUP, 0, W+WEEK).points[USER], 1)
        self.assertEqual(self.db.execute('SELECT count(*) FROM rating_events').fetchone()[0], 1)
        await dp.feed_update(bot, dm('/rating'))
        self.assertIn('Рейтинг комментаторов', session.of(SendMessage)[-1].text)
        await dp.feed_update(bot, press(ADMIN, 'r:settings', 500, private=True))
        self.assertIn('Настройки', session.of(SendMessage)[-1].text)


class RatingTest(Ledger, unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.setup_db()
        self.session = RatingSession()
        self.bot = Bot('42:TEST', session=self.session)
        self.reports = Reports(self.bot, G, self.r)
        self.dp = Dispatcher(group_id=G, reports=self.reports, store=Obj(ratings=self.r))
        self.dp.include_router(rating_menu.router)
        self.addCleanup(setattr, rating_menu.router, '_parent_router', None)
        mock = patch('time.time', return_value=NOW)
        mock.start()
        self.addCleanup(mock.stop)

    async def feed(self, event):
        await self.dp.feed_update(self.bot, event)

    async def click(self, data, uid=ADMIN):
        await self.feed(press(uid, data, 500, private=True))

    def last(self):
        return self.session.of(SendMessage)[-1]

    def public(self):
        return [s for s in self.session.of(SendMessage) if s.chat_id < 0]

    def button(self, row=0, col=0):
        return self.last().reply_markup.inline_keyboard[row][col].callback_data

    async def test_real_reaction_update(self):
        self.r.record(message(1, W), author(1))
        data = dict(chat=dict(id=G, type='supergroup'), message_id=1, date=W+1,
                    user=dict(id=2, first_name='Вася', is_bot=False), old_reaction=[],
                    new_reaction=[dict(type='emoji', emoji='🔥')])
        for i in [3, 3]:
            await self.feed(Update.model_validate({'update_id': i, 'message_reaction': data}))
        self.assertEqual(self.result().points[1], 2)
        data['new_reaction'] = []
        await self.feed(Update.model_validate({'update_id': 4, 'message_reaction': data}))
        self.assertFalse(self.result().points)

    async def test_quiet_weeks(self):
        await self.reports.tick(NOW)
        self.r.record(message(1, W), author(1))
        await self.reports.tick(NOW)
        self.assertFalse(self.session.of(SendMessage))
        self.seed()
        self.r.save_draft(G, W-WEEK, self.result().table(10), 'old', 'old', G, ADMIN)
        self.r.transition(self.r.report(G, W-WEEK), 'published')
        await Reports(self.bot, G, self.r).tick(NOW)
        self.assertFalse(self.session.of(SendMessage))
        self.assertIn('совпали', weekly(self.r, G, W, ())[1])

    async def test_private_before_confirm_restart_and_double_click(self):
        self.seed()
        await self.reports.tick(NOW-1)
        self.assertFalse(self.session.of(SendMessage))
        await self.reports.tick(NOW)
        await Reports(self.bot, G, self.r).tick(NOW+1)
        self.assertEqual(len(self.session.of(SendMessage)), 1)
        self.assertEqual(self.last().chat_id, ADMIN)
        original = self.last().text
        confirm = self.button()
        await self.click(confirm.replace(':confirm:', ':send:'))
        await self.click(confirm)
        send = self.button()
        await self.click(send, USER)
        self.assertFalse(self.public())
        await asyncio.gather(self.click(send), self.click(send))
        self.assertEqual([x.text for x in self.public()], [original])
        self.assertEqual(self.r.report(G, W)['status'], 'published')
        await self.reports.tick(NOW+3600)
        self.assertEqual(len(self.public()), 1)

    async def test_skipped_and_deferred(self):
        self.seed()
        await self.reports.tick(NOW)
        await self.click(self.button(1))
        await self.click(self.button(1))
        self.assertEqual(self.r.report(G, W)['status'], 'later')
        await self.reports.tick(NOW+3599)
        self.assertEqual(self.r.report(G, W)['status'], 'later')
        await self.reports.tick(NOW+3600)
        await self.click(self.button(1))
        await self.click(self.button(1, 1))
        await self.reports.tick(NOW+7200)
        self.assertEqual(self.r.report(G, W)['status'], 'skipped')
        self.assertFalse(self.public())

    async def test_manual_edit_recalc_and_privacy(self):
        self.seed()
        await self.feed(dm('/rating'))
        await self.click('r:draft')
        await self.click(self.button(1))
        await self.click(self.button())
        await self.feed(dm('Обновлённый отчёт'))
        self.assertEqual(self.last().text, 'Обновлённый отчёт')
        await self.click(self.button(1))
        await self.click(self.button(0, 1))
        self.assertIn('Комментаторы недели', self.last().text)
        await self.click(self.button())
        old = self.button()
        await self.feed(dm('/me', 1))
        await self.click(self.button(1), 1)
        self.assertTrue(self.r.hidden(G, 1))
        await self.click(old)
        self.assertFalse(self.public())

    async def test_no_owner_or_outdated_report(self):
        self.seed()
        await self.reports.tick(NOW)
        await self.click(self.button())
        send = self.button()
        self.session.owner = USER
        await self.click(send)
        self.session.owner = ADMIN
        with patch('time.time', return_value=NOW+WEEK):
            await self.click(send)
        self.assertFalse(self.public())

    async def test_blocked_dm_never_falls_back_to_public(self):
        self.session.fail = ADMIN
        self.seed()
        await self.reports.tick(NOW)
        self.assertFalse(self.public())
        self.assertEqual(self.r.report(G, W)['status'], 'later')

    async def test_nonmember_commenter_can_hide_without_repeated_notifications(self):
        self.seed()
        self.session.status = 'left'
        await self.reports.tick(NOW)
        await self.feed(dm('/me', 1))
        self.assertIn('Моя статистика', self.last().text)
        for action in ['hide', 'visible', 'hide', 'visible']:
            await self.click('r:' + action, 1)
            self.assertEqual(self.r.hidden(G, 1), action == 'hide')
            await Reports(self.bot, G, self.r).tick(NOW+120)
        self.assertEqual(len([s for s in self.session.of(SendMessage) if s.chat_id == ADMIN]), 1)
        self.assertEqual(self.r.report(G, W)['status'], 'stale')
        await self.click('r:draft')
        self.assertIn('Комментаторы недели', self.last().text)

    async def test_no_channel_access_does_not_grant_group_owner_rights(self):
        self.seed()
        self.session.channel_denied = True
        await self.reports.tick(NOW)
        self.assertFalse(self.session.of(SendMessage))
        await self.feed(dm('/rating'))
        self.assertIn('связанном канале', self.last().text)
        self.assertIsNone(self.r.report(G, W))

    async def test_rejected_send_requires_new_confirmation(self):
        self.seed()
        await self.reports.tick(NOW)
        await self.click(self.button())
        old = self.button()
        self.session.fail = G
        await self.click(old)
        self.assertEqual(self.r.report(G, W)['status'], 'draft')
        self.session.fail = None
        await self.click(old)
        self.assertFalse(self.public())
        await self.click('r:draft')
        await self.click(self.button())
        await self.click(self.button())
        self.assertEqual(len(self.public()), 1)

    async def test_uncertain_public_send_never_retries(self):
        self.session.failure = TelegramNetworkError
        self.seed()
        await self.reports.tick(NOW)
        await self.click(self.button())
        confirm = self.button()
        self.session.fail = G
        await self.click(confirm)
        self.session.fail = None
        self.assertEqual(self.r.report(G, W)['status'], 'sending')
        await Reports(self.bot, G, self.r).tick(NOW + 3600)
        await self.click(confirm)
        self.assertFalse(self.public())

    async def test_channel_destination_needs_second_confirmation(self):
        self.seed()
        self.session.can_post = True
        await self.click('r:set:channel')
        await self.reports.tick(NOW)
        await self.click(self.button())
        self.assertFalse(self.public())
        self.assertIn('в канале', self.last().reply_markup.inline_keyboard[0][0].text)
        await self.click(self.button())
        self.assertEqual([msg.chat_id for msg in self.public()], [CHANNEL])

    async def test_only_owner_can_configure(self):
        await self.click('r:set:channel', USER)
        self.assertFalse(self.r.config(G)['channel'])
        await self.click('r:set:channel')
        self.assertTrue(self.r.config(G)['channel'])
        await self.click('r:weight:0')
        self.assertEqual(self.r.config(G)['weights']['👍'], 2)
        self.seed()
        await self.reports.tick(NOW)
        await self.click(self.button())
        await self.click(self.button())
        self.assertIn('Нет права', self.last().text)
        self.assertFalse(self.public())
