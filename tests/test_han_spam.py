import logging
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram import types
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import BanChatMember, BanChatSenderChat, DeleteMessage, GetChatMember


SOURCE = Path(__file__).resolve().parents[1] / "src" / "shaantispambot"
config = SimpleNamespace(telegram_bot_token="123:test", exceptions_channel=-10099)
with patch.object(sys, "path", [str(SOURCE), *sys.path]), patch.dict(sys.modules, config=SimpleNamespace(
    config=config, logger=logging.getLogger(__name__), APP_PATH=SOURCE,
)):
    import botmain


SPAM = "招代收，日赚8000，看我主业"


class HanSpamTests(unittest.TestCase):
    def test_text(self):
        for text in (SPAM, "看我主业", "日赚８０００！", "招代收\n看我主业", "招" * 120):
            with self.subTest(text=text):
                self.assertTrue(botmain.is_short_han_spam(text))
        for text in (None, "", "8000，！？", "Перевод 招代收", "看我 profile", "招" * 121, "日本です"):
            with self.subTest(text=text):
                self.assertFalse(botmain.is_short_han_spam(text))

    def test_url_offsets_and_link_only(self):
        prefix = "𠀀，"
        url = "https://example.org/" + "a" * 150 + "/主业"
        entity = types.MessageEntity(type="url", offset=3, length=len(url))
        self.assertTrue(botmain.is_short_han_spam(prefix + url + "。", [entity]))
        self.assertFalse(botmain.is_short_han_spam(prefix + url + " перевод", [entity]))
        self.assertFalse(botmain.is_short_han_spam(url, [entity.model_copy(update={"offset": 0})]))


class ModerationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.bot = botmain.bot
        self.bot.username = "test_bot"
        self.member = SimpleNamespace(status="member")
        self.api = AsyncMock(return_value=self.member)
        self.enterContext(patch.object(self.bot.session, "make_request", self.api))
        self.enterContext(patch.object(botmain, "post_logging_message", new_callable=AsyncMock))
        self.enterContext(patch.dict(botmain.member_status_cache, clear=True))
        self.chat = {"id": -1001, "type": "supergroup", "title": "Группа"}
        self.user = {"id": 42, "is_bot": False, "first_name": "Sergey"}
        self.channel = {"id": -1008, "type": "channel", "title": "Канал"}

    async def deliver(self, **fields):
        message = {"message_id": 17, "date": 1, "text": SPAM, "chat": self.chat, "from": self.user, **fields}
        event = "channel_post" if message["chat"]["type"] == "channel" else "message"
        update = types.Update.model_validate({"update_id": 1, event: message}, context={"bot": self.bot})
        self.api.reset_mock()
        await botmain.dp.feed_update(self.bot, update)
        return [call.args[1] for call in self.api.await_args_list]

    async def test_user_ban_and_delete(self):
        url = "t.me/example"
        caption = SPAM + " " + url + " @offer"
        links = [{"type": "url", "offset": len(SPAM) + 1, "length": len(url)},
                 {"type": "mention", "offset": caption.index("@"), "length": len("@offer")}]
        for fields in ({}, {"text": None, "caption": caption, "caption_entities": links}, {"chat": self.channel},
                       {"chat": {**self.chat, "type": "group"}},
                       {"from": {**self.user, "is_bot": True}}):
            methods = await self.deliver(**fields)
            self.assertEqual([m.user_id for m in methods if isinstance(m, BanChatMember)], [42])
            self.assertEqual([m.message_id for m in methods if isinstance(m, DeleteMessage)], [17])

    async def test_admin_private_and_mixed_text(self):
        for fields in ({"chat": {"id": 42, "type": "private"}},
                       {"text": "Разбираем фразу " + SPAM}, {"text": "8000", "from": {**self.user, "first_name": "日赚"}}):
            methods = await self.deliver(**fields)
            self.assertFalse(any(isinstance(m, (BanChatMember, DeleteMessage)) for m in methods))
        botmain.member_status_cache.clear()
        self.member.status = "administrator"
        self.assertEqual([type(m) for m in await self.deliver()], [GetChatMember])

    async def test_existing_spam_actions(self):
        for text, ban in (("лучшее казино", True), ("@another_bot", False)):
            methods = await self.deliver(text=text)
            self.assertTrue(any(isinstance(m, DeleteMessage) for m in methods))
            self.assertEqual(any(isinstance(m, BanChatMember) for m in methods), ban)

    async def test_sender_chat(self):
        methods = await self.deliver(sender_chat=self.channel)
        self.assertEqual([m.sender_chat_id for m in methods if isinstance(m, BanChatSenderChat)], [-1008])
        self.assertTrue(any(isinstance(m, DeleteMessage) for m in methods))
        self.assertFalse(any(isinstance(m, (GetChatMember, BanChatMember)) for m in methods))
        self.assertEqual(await self.deliver(sender_chat=self.chat), [])

    async def test_channel_post_and_discussion_copy(self):
        for fields in ({"chat": self.channel, "from": None, "sender_chat": self.channel},
                       {"chat": self.channel, "from": None},
                       {"sender_chat": self.channel, "is_automatic_forward": True}):
            methods = await self.deliver(**fields)
            self.assertTrue(any(isinstance(m, DeleteMessage) for m in methods))
            self.assertFalse(any(isinstance(m, (BanChatSenderChat, BanChatMember)) for m in methods))
        log_chat = {**self.channel, "id": config.exceptions_channel}
        self.assertEqual(await self.deliver(chat=log_chat, sender_chat=log_chat, **{"from": None}), [])

    async def test_delete_after_failed_ban(self):
        async def reject_ban(bot, method, **kwargs):
            if isinstance(method, BanChatMember):
                raise TelegramBadRequest(method=method, message="insufficient rights")
            return self.member

        self.api.side_effect = reject_ban
        with self.assertLogs(botmain.logger, level="ERROR"):
            methods = await self.deliver()
        self.assertIsInstance(methods[-1], DeleteMessage)
