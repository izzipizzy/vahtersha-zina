"""Сценарии целиком: апдейты Telegram идут через диспетчер, ответы API подменены."""

import asyncio
import itertools
import sqlite3
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot, Dispatcher
from aiogram.client.session.base import BaseSession
from aiogram.methods import (
    AnswerCallbackQuery,
    BanChatMember,
    DeleteMessage,
    GetChat,
    GetChatAdministrators, GetChatMember,
    SendMessage,
    SendPhoto,
    SendSticker,
    UnbanChatMember,
)
from aiogram.types import Message, Update

from zina.config import Config
from zina.handlers import router
from zina.storage import Memory, Storage

GROUP = -1001
CHANNEL = -1002
ALIEN_CHANNEL = -1003
ADMIN = 10
USER = 20
THREAD_ROOT = 500


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls = []
        self._ids = itertools.count(1000)

    async def make_request(self, bot, method, timeout=None):
        self.calls.append(method)
        if isinstance(method, GetChatMember):
            assert method.chat_id == GROUP
            return SimpleNamespace(status='administrator' if method.user_id in (ADMIN, bot.id) else 'member',
                                   can_restrict_members=True, can_delete_messages=True)
        if isinstance(method, GetChatAdministrators):
            return [SimpleNamespace(user=SimpleNamespace(id=ADMIN))]
        if isinstance(method, GetChat):
            return SimpleNamespace(linked_chat_id=CHANNEL)
        if isinstance(method, SendMessage):
            return Message.model_validate(
                {"message_id": next(self._ids), "date": int(time.time()),
                 "chat": {"id": method.chat_id, "type": "supergroup"}, "text": method.text}
            )
        return True

    async def close(self):
        pass

    async def stream_content(self, *args, **kwargs):
        yield b""

    def of(self, kind):
        return [c for c in self.calls if isinstance(c, kind)]


_update_ids = itertools.count(1)
_message_ids = itertools.count(1)


def comment(text, user_id=USER, sender_chat=None, name="Вася", **extra):
    """Комментарий в ветке поста. text=None — сообщение без текста (передайте фото/стикер в extra)."""
    msg = {
        "message_id": next(_message_ids),
        "date": int(time.time()),
        "chat": {"id": GROUP, "type": "supergroup", "title": "Обсуждение"},
        "from": {"id": user_id, "is_bot": False, "first_name": name},
        "message_thread_id": THREAD_ROOT,
        "reply_to_message": {
            "message_id": THREAD_ROOT, "date": int(time.time()),
            "chat": {"id": GROUP, "type": "supergroup"}, "text": "пост",
        },
    }
    if sender_chat:
        msg["from"] = {"id": 136817688, "is_bot": True, "first_name": "Channel_Bot"}
        msg["sender_chat"] = {"id": sender_chat, "type": "channel", "title": "Канал"}
    if text is not None:
        msg["text"] = text
    msg.update(extra)
    return Update.model_validate({"update_id": next(_update_ids), "message": msg})


def dm(text, user_id=ADMIN):
    return comment(text, user_id=user_id, chat={'id': user_id, 'type': 'private'})


def press(user_id, data, message_id, private=False):
    return Update.model_validate({
        "update_id": next(_update_ids),
        "callback_query": {
            "id": str(next(_update_ids)), "chat_instance": "x", "data": data,
            "from": {"id": user_id, "is_bot": False, "first_name": "Кто-то"},
            "message": {"message_id": message_id, "date": int(time.time()),
                        "chat": {'id': user_id, 'type': 'private'} if private else {"id": GROUP, "type": "supergroup"}, "text": "капча"},
        },
    })


class FlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.session = FakeSession()
        self.bot = Bot("42:TEST", session=self.session)
        self.mem = Memory()
        self.cfg = Config(token="x", captcha_timeout=60, fail_ban_minutes=15, db_path="")
        self.dp = Dispatcher(group_id=GROUP, cfg=self.cfg, mem=self.mem, store=Storage(f"{self.tmp.name}/z.db"))
        self.dp.include_router(router)

    async def asyncTearDown(self):
        for p in self.mem.pending.values():
            p.task.cancel()
        router._parent_router = None  # чтобы следующий тест мог подключить router заново
        self.tmp.cleanup()

    async def feed(self, update):
        await self.dp.feed_update(self.bot, update)

    def captcha(self):
        return self.mem.pending[(GROUP, USER)]

    async def test_newcomer_gets_captcha_and_passes(self):
        await self.feed(comment("Привет всем"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        sent = self.session.of(SendMessage)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0].reply_parameters.message_id, THREAD_ROOT)
        self.assertIn("пропуск", sent[0].text)

        # пока висит капча — новые сообщения удаляются, новой капчи нет
        await self.feed(comment("ау?"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 2)
        self.assertEqual(len(self.session.of(SendMessage)), 1)

        p = self.captcha()
        # чужой человек жмёт кнопку — не засчитывается
        await self.feed(press(999, f"z:{USER}:{p.correct}", p.message_id))
        self.assertIn((GROUP, USER), self.mem.pending)

        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.dp['store'].is_verified((GROUP, USER)))
        self.assertEqual(self.session.of(BanChatMember), [])

        deleted_before = len(self.session.of(DeleteMessage))
        await self.feed(comment("Нормальный комментарий"))
        self.assertEqual(len(self.session.of(DeleteMessage)), deleted_before)
        await self.feed(comment("Горячие фото в моём профиле"))
        self.assertEqual(len(self.session.of(DeleteMessage)), deleted_before + 1)

    async def test_existing_database_migration_preserves_settings(self):
        path = f'{self.tmp.name}/old.db'
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE chats(chat_id INTEGER PRIMARY KEY, words TEXT, block_channels INTEGER)')
            db.execute('INSERT INTO chats VALUES(?, ?, 0)', (GROUP, '["test"]'))
        db.close()
        store = Storage(path)
        store.verify((GROUP, USER))
        self.assertTrue(store.is_verified((GROUP, USER)))
        self.assertEqual(store.get(GROUP).words, ['test'])
        self.assertFalse(store.get(GROUP).block_channels)

    async def test_write_failure_does_not_ban_or_discard_comment(self):
        await self.feed(comment('Привет'))
        p = self.captcha()
        with patch.object(self.dp['store'], 'verify', side_effect=sqlite3.OperationalError), self.assertLogs('zina'):
            await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id))
        self.assertFalse(self.session.of(BanChatMember))
        self.assertFalse(self.mem.pending)
        self.assertFalse(self.dp['store'].is_verified((GROUP, USER)))
        self.assertEqual(len(self.reposts()), 1)

    async def test_pass_survives_restart_and_spam_filter_stays_active(self):
        await self.feed(comment('Привет'))
        p = self.captcha()
        await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id))
        self.dp['mem'] = self.mem = Memory()
        self.dp['store'] = Storage(f'{self.tmp.name}/z.db')
        self.session.calls.clear()
        await self.feed(comment('Вторая ветка', message_thread_id=777))
        self.assertFalse(self.session.of(DeleteMessage))
        await self.feed(comment('Горячие фото в моём профиле'))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        self.assertFalse(self.session.of(SendMessage))
        self.assertFalse(self.mem.pending)
        self.assertFalse(self.session.of(BanChatMember))

    async def test_verification_is_scoped_and_deleted_with_group(self):
        store = self.dp['store']
        store.verify((GROUP, USER))
        store.verify((GROUP, USER))
        self.assertFalse(store.is_verified((GROUP, USER + 1)))
        self.assertFalse(store.is_verified((GROUP - 1, USER)))
        store.verify((GROUP - 1, USER))
        store.delete(GROUP)
        reopened = Storage(f'{self.tmp.name}/z.db')
        self.assertFalse(reopened.is_verified((GROUP, USER)))
        self.assertTrue(reopened.is_verified((GROUP - 1, USER)))

    async def pass_during_delete(self, text, deleted=True):
        await self.feed(comment('Первый'))
        p = self.captcha()
        second = comment(text)

        async def delete(bot, chat_id, message_id):
            if message_id == second.message.message_id:
                await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id))
                return deleted
            return True

        with patch('zina.handlers.safe_delete', delete):
            await self.feed(second)
        self.assertTrue(self.dp['store'].is_verified((GROUP, USER)))
        self.assertFalse(self.mem.pending)
        self.assertEqual(self.mem.stat(GROUP).passed, 1)
        self.assertFalse(self.session.of(BanChatMember))

    async def test_pass_during_delete_returns_second_comment_without_captcha(self):
        await self.pass_during_delete('Второй')
        self.assertEqual(len(self.reposts()), 2)
        self.assertIn('Второй', self.reposts()[1].text)
        self.assertEqual(len(self.session.of(SendMessage)), 3)

    async def test_pass_during_failed_delete_does_not_duplicate_comment(self):
        await self.pass_during_delete('Второй', deleted=False)
        self.assertEqual(len(self.reposts()), 1)

    async def test_pass_during_delete_does_not_republish_spam(self):
        await self.pass_during_delete('Горячие фото в моём профиле')
        self.assertEqual(len(self.reposts()), 1)

    async def test_wrong_answer_bans_temporarily(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        wrong = (p.correct + 1) % 3
        await self.feed(press(USER, f"z:{USER}:{wrong}", p.message_id))
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertGreater(bans[0].until_date, time.time() + 14 * 60)
        self.assertFalse(self.dp['store'].is_verified((GROUP, USER)))

    async def test_timeout_bans(self):
        self.dp["cfg"] = Config(token="x", captcha_timeout=0, fail_ban_minutes=15, db_path="")
        await self.feed(comment("Привет"))
        await asyncio.sleep(0.05)
        self.assertNotIn((GROUP, USER), self.mem.pending)
        self.assertEqual(len(self.session.of(BanChatMember)), 1)

    async def test_spam_from_newcomer_is_banned_without_captcha(self):
        await self.feed(comment("пoрнo бесплатно, пиши в лс"))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)
        self.assertEqual(self.session.of(SendMessage), [])
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertIsNone(bans[0].until_date)

    async def test_spammy_name_is_banned(self):
        await self.feed(comment("привет", name="Катя 🔞 порно"))
        self.assertEqual(len(self.session.of(BanChatMember)), 1)

    async def test_channel_posts_admins_and_channels(self):
        await self.feed(comment("пост канала", is_automatic_forward=True, user_id=777000))
        await self.feed(comment("ответ от имени своего канала", sender_chat=CHANNEL))
        await self.feed(comment("я админ", user_id=ADMIN))
        self.assertEqual(self.session.of(DeleteMessage), [])

        await self.feed(comment("заходите ко мне", sender_chat=ALIEN_CHANNEL))
        self.assertEqual(len(self.session.of(DeleteMessage)), 1)

    async def test_admin_adds_custom_word(self):
        await self.feed(dm('/addword казино, ставки'))
        self.assertEqual(self.dp["store"].get(GROUP).words, ["казино", "ставки"])
        await self.feed(dm('/addword привет', USER))
        self.assertEqual(self.dp['store'].get(GROUP).words, ['казино', 'ставки'])

    async def test_private_status_and_settings(self):
        for text in ['/start', '/zina', '/channels off', '/addword test', '/words', '/delword test']:
            await self.feed(dm(text))
        sent = self.session.of(SendMessage)
        self.assertEqual([s.chat_id for s in sent], [ADMIN]*6)
        self.assertIn('test', sent[4].text)
        self.assertFalse(self.dp['store'].get(GROUP).block_channels)
        self.assertEqual(self.dp['store'].get(GROUP).words, [])

    async def test_no_public_admin_responses(self):
        for text in ['/zina', '/addword spam', '/unban', '/words']:
            await self.feed(comment(text, user_id=ADMIN))
        self.assertEqual(self.session.of(SendMessage), [])
        self.assertEqual(len(self.session.of(DeleteMessage)), 4)
        self.assertEqual(self.dp['store'].get(GROUP).words, [])

    async def test_channels_cannot_use_commands(self):
        for sender in (CHANNEL, ALIEN_CHANNEL):
            await self.feed(comment('/addword казино', sender_chat=sender))
            self.assertEqual(self.dp['store'].get(GROUP).words, [])

    async def test_old_button_does_not_consume_challenge(self):
        await self.feed(comment('hello'))
        p = self.captcha()
        await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id + 10))
        self.assertIs(self.captcha(), p)

    async def test_cached_admin_cannot_change_settings(self):
        self.mem.set_admins(GROUP, {USER})
        await self.feed(dm('/addword казино', USER))
        self.assertEqual(self.dp['store'].get(GROUP).words, [])

    def reposts(self):
        """Что Зина опубликовала, кроме самой капчи."""
        return [c for c in self.session.calls
                if isinstance(c, (SendMessage, SendPhoto, SendSticker)) and "пропуск" not in (getattr(c, "text", "") or "")]

    async def test_rating_write_failure_does_not_interrupt_captcha(self):
        await self.feed(comment('first'))
        await self.feed(comment('second'))
        p = self.captcha()
        with patch.object(self.dp['store'].ratings, 'record', side_effect=sqlite3.OperationalError), self.assertLogs('zina'):
            await self.feed(press(USER, f'z:{USER}:{p.correct}', p.message_id))
        self.assertEqual(len(self.reposts()), 2)
        self.assertEqual(len(self.session.of(AnswerCallbackQuery)), 1)
        self.assertTrue(self.dp['store'].is_verified((GROUP, USER)))

    async def test_comment_is_published_after_passing(self):
        await self.feed(comment("Классный пост, <спасибо>!"))
        await self.feed(comment("И ещё вопрос"))  # второй, пока висит капча
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))

        posts = self.reposts()
        self.assertEqual(len(posts), 2)
        self.assertIn('href="tg://user?id=20"', posts[0].text)
        self.assertIn("Классный пост, &lt;спасибо&gt;!", posts[0].text)  # HTML экранирован
        self.assertIn("И ещё вопрос", posts[1].text)
        self.assertEqual(posts[0].reply_parameters.message_id, THREAD_ROOT)
        answer = self.session.of(AnswerCallbackQuery)[-1]
        self.assertIn("опубликовала", answer.text)

    async def test_photo_and_sticker_are_published(self):
        photo = [{"file_id": "PHOTO", "file_unique_id": "p", "width": 10, "height": 10}]
        await self.feed(comment(None, photo=photo, caption="Мой кот"))
        sticker = {"file_id": "STICKER", "file_unique_id": "s", "type": "regular",
                   "width": 10, "height": 10, "is_animated": False, "is_video": False}
        await self.feed(comment(None, sticker=sticker))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))

        sent_photo = self.session.of(SendPhoto)
        self.assertEqual(len(sent_photo), 1)
        self.assertEqual(sent_photo[0].photo, "PHOTO")
        self.assertIn("Мой кот", sent_photo[0].caption)
        self.assertIn("tg://user?id=20", sent_photo[0].caption)
        self.assertEqual(len(self.session.of(SendSticker)), 1)
        # перед стикером — подпись с автором
        self.assertTrue(any("tg://user?id=20" in (m.text or "") for m in self.session.of(SendMessage)))

    async def test_nothing_published_on_wrong_answer(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{(p.correct + 1) % 3}", p.message_id))
        self.assertEqual(self.reposts(), [])

    async def test_spam_while_waiting_bans(self):
        await self.feed(comment("Привет"))
        await self.feed(comment("пиши мне в лс, покажу фото"))
        self.assertNotIn((GROUP, USER), self.mem.pending)
        bans = self.session.of(BanChatMember)
        self.assertEqual(len(bans), 1)
        self.assertIsNone(bans[0].until_date)
        self.assertEqual(self.reposts(), [])

    async def test_unban_list_and_button(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{(p.correct + 1) % 3}", p.message_id))  # ошибся -> бан

        await self.feed(dm('/unban'))
        listing = self.session.of(SendMessage)[-1]
        button = listing.reply_markup.inline_keyboard[0][0]
        self.assertIn("Кто-то", button.text)  # имя того, кто ошибся с ответом
        self.assertEqual(button.callback_data, f"u:{USER}")

        await self.feed(press(USER, f'u:{USER}', 555, private=True))
        await self.feed(press(ADMIN, f'u:{USER}', 555))
        self.assertEqual(self.session.of(UnbanChatMember), [])

        await self.feed(press(ADMIN, f'u:{USER}', 555, private=True))
        unban = self.session.of(UnbanChatMember)[0]
        self.assertEqual((unban.chat_id, unban.user_id, unban.only_if_banned), (GROUP, USER, True))
        self.assertEqual(self.mem.active_bans(GROUP), {})

    async def test_expired_bans_are_hidden(self):
        self.mem.record_ban(GROUP, USER, "Вася", int(time.time()) - 1)
        self.mem.record_ban(GROUP, 30, "Спамер", None)
        self.assertEqual(list(self.mem.active_bans(GROUP)), [30])

    async def test_answers_callback(self):
        await self.feed(comment("Привет"))
        p = self.captcha()
        await self.feed(press(USER, f"z:{USER}:{p.correct}", p.message_id))
        self.assertTrue(self.session.of(AnswerCallbackQuery))


if __name__ == "__main__":
    unittest.main()
