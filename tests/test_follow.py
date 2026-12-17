"""開始讀書通知（/follow）的測試。執行：python -m unittest discover tests"""
import asyncio
import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# 必須在 import bot 之前設定，避免測試建立或寫入真正的資料庫檔案
os.environ["DB_PATH"] = ":memory:"
os.environ["TIMEZONE"] = "Asia/Taipei"

import discord  # noqa: E402

import bot  # noqa: E402
from db import Database  # noqa: E402

G = 1
ME, FAN, OTHER = 100, 200, 300
VOICE_CH, VOICE_CH2 = 60, 61
T0 = 1_760_000_000


class FollowDbTest(unittest.TestCase):
    def setUp(self):
        self.db = Database(":memory:")

    def test_off_until_enabled_then_follows_everyone_but_self(self):
        self.assertEqual(self.db.get_follow(G, FAN), (False, "all", []))
        self.assertEqual(self.db.get_followers(G, ME), [])
        self.db.set_follow_enabled(G, FAN, True)
        self.assertEqual(self.db.get_followers(G, ME), [FAN])
        self.assertEqual(self.db.get_followers(G, FAN), [])
        self.assertEqual(self.db.get_followers(G + 1, ME), [])

    def test_remove_and_add_back(self):
        self.db.set_follow_enabled(G, FAN, True)
        self.assertTrue(self.db.set_following(G, FAN, ME, False))
        self.assertFalse(self.db.set_following(G, FAN, ME, False))
        self.assertEqual(self.db.get_followers(G, ME), [])
        self.assertEqual(self.db.get_followers(G, OTHER), [FAN])
        self.assertTrue(self.db.set_following(G, FAN, ME, True))
        self.assertEqual(self.db.get_followers(G, ME), [FAN])

    def test_cleared_list_only_follows_added_members(self):
        self.db.set_follow_enabled(G, FAN, True)
        self.db.reset_follow_list(G, FAN, "none")
        self.assertEqual(self.db.get_followers(G, ME), [])
        self.assertTrue(self.db.set_following(G, FAN, ME, True))
        self.assertEqual(self.db.get_followers(G, ME), [FAN])
        self.assertEqual(self.db.get_followers(G, OTHER), [])
        self.assertTrue(self.db.set_following(G, FAN, ME, False))
        self.assertEqual(self.db.get_followers(G, ME), [])

    def test_disabling_keeps_list_and_editing_list_does_not_enable(self):
        self.db.set_following(G, FAN, ME, False)
        self.db.reset_follow_list(G, FAN, "none")
        self.db.set_following(G, FAN, ME, True)
        self.assertEqual(self.db.get_follow(G, FAN), (False, "none", [ME]))
        self.db.set_follow_enabled(G, FAN, True)
        self.db.set_follow_enabled(G, FAN, False)
        self.assertEqual(self.db.get_follow(G, FAN), (False, "none", [ME]))


    def test_hidden_member_has_no_followers_until_shown(self):
        self.db.set_follow_enabled(G, FAN, True)
        self.db.set_follow_hidden(G, ME, True)
        self.db.set_follow_hidden(G, ME, True)  # 重複設定不會出錯
        self.db.set_following(G, FAN, ME, True)
        self.assertEqual(self.db.get_followers(G, ME), [])
        self.assertEqual(self.db.get_followers(G, OTHER), [FAN])
        self.assertFalse(self.db.is_follow_hidden(G + 1, ME))  # 依伺服器分開
        self.db.set_follow_hidden(G, ME, False)
        self.assertEqual(self.db.get_followers(G, ME), [FAN])


class FollowBotTestCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database(":memory:")
        for target, attr, value in (
            (bot.bot, "db", self.db),
            (bot.bot, "refresh_panel", AsyncMock()),
            (bot.bot, "request_panel_refresh", MagicMock()),
            (bot.bot, "panel_timers", {}),
            (bot.time, "time", MagicMock(return_value=T0)),
        ):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.follower = MagicMock(id=FAN)
        self.follower.send = AsyncMock()
        self.guild = MagicMock(id=G)
        self.guild.name = "讀書會"
        self.guild.get_member.return_value = None
        self.guild.fetch_member = AsyncMock(return_value=self.follower)
        self.member = MagicMock(id=ME, bot=False, guild=self.guild)
        self.member.display_name = "小*明"
        self.db.set_channel(G, VOICE_CH, "study")
        self.db.set_channel(G, VOICE_CH2, "study")

    def interaction(self, user):
        it = MagicMock(guild_id=G, channel_id=50, guild=self.guild, user=user)
        it.response.send_message = AsyncMock()
        it.response.defer = AsyncMock()
        it.followup.send = AsyncMock()
        it.delete_original_response = AsyncMock()
        return it


class NotifyTest(FollowBotTestCase):
    def setUp(self):
        super().setUp()
        self.db.set_follow_enabled(G, FAN, True)

    async def drain(self):
        await asyncio.gather(*bot.bot.follow_tasks)

    async def voice(self, before, after):
        states = [MagicMock(channel=MagicMock(id=c) if c else None) for c in (before, after)]
        await bot.bot.on_voice_state_update(self.member, *states)
        await self.drain()

    async def press(self, category):
        await bot.panel_enter(self.interaction(self.member), category)
        await self.drain()

    async def test_voice_start_sends_dm(self):
        await self.voice(None, VOICE_CH)
        self.guild.fetch_member.assert_awaited_once_with(FAN)
        self.follower.send.assert_awaited_once_with("📚 **小\\*明** 已開始讀書！（讀書會）")

    async def test_hidden_member_start_sends_nothing(self):
        self.db.set_follow_hidden(G, ME, True)
        await self.voice(None, VOICE_CH)
        await self.voice(VOICE_CH, None)
        await self.press("work")
        self.follower.send.assert_not_awaited()

    async def test_panel_start_sends_dm_per_category(self):
        await self.press("rest")
        await self.press("eat")
        self.follower.send.assert_not_awaited()
        await self.press("study")
        await self.press("work")
        self.assertEqual(self.follower.send.await_count, 2)
        self.assertIn("已開始工作", self.follower.send.call_args.args[0])

    async def test_moving_between_study_places_is_not_a_new_start(self):
        await self.press("study")
        bot.time.time.return_value += 3600
        await self.voice(None, VOICE_CH)
        bot.time.time.return_value += 3600
        await self.voice(VOICE_CH, VOICE_CH2)
        self.assertEqual(self.follower.send.await_count, 1)

    async def test_short_break_is_quiet_but_long_break_notifies(self):
        await self.voice(None, VOICE_CH)
        await self.voice(VOICE_CH, None)
        bot.time.time.return_value += bot.FOLLOW_QUIET_SECONDS - 1
        await self.voice(None, VOICE_CH)
        self.assertEqual(self.follower.send.await_count, 1)
        await self.voice(VOICE_CH, None)
        bot.time.time.return_value += bot.FOLLOW_QUIET_SECONDS
        await self.voice(None, VOICE_CH)
        self.assertEqual(self.follower.send.await_count, 2)

    async def test_unreachable_follower_is_turned_off_and_others_still_notified(self):
        self.db.set_follow_enabled(G, OTHER, True)
        self.follower.send.side_effect = [discord.Forbidden(MagicMock(status=403, reason="x"), "no"), None]
        await self.voice(None, VOICE_CH)
        self.assertEqual(self.follower.send.await_count, 2)
        self.assertEqual(self.db.get_followers(G, ME), [OTHER])

    async def test_temporary_error_keeps_notifications_on(self):
        self.follower.send.side_effect = discord.DiscordServerError(MagicMock(status=503, reason="x"), "busy")
        with self.assertLogs("timerecord", "WARNING"):
            await self.voice(None, VOICE_CH)
        self.assertEqual(self.db.get_followers(G, ME), [FAN])


class FollowCommandTest(FollowBotTestCase):
    async def run_cmd(self, name, **kwargs):
        it = self.interaction(self.follower)
        await getattr(bot, f"follow_{name}_cmd").callback(it, **kwargs)
        call = it.followup.send.call_args or it.response.send_message.call_args
        self.assertTrue(call.kwargs["ephemeral"])
        return call.args[0]

    async def test_on_sends_test_dm_and_follows_everyone(self):
        text = await self.run_cmd("on")
        self.follower.send.assert_awaited_once()
        self.assertIn("所有人", text)
        self.assertEqual(self.db.get_followers(G, ME), [FAN])

    async def test_on_with_closed_dm_stays_off(self):
        self.follower.send.side_effect = discord.Forbidden(MagicMock(status=403, reason="x"), "no")
        self.assertIn("沒辦法私訊你", await self.run_cmd("on"))
        self.assertFalse(self.db.get_follow(G, FAN)[0])

    async def test_list_editing(self):
        member = MagicMock(id=ME, bot=False, mention=f"<@{ME}>")
        self.assertIn(f"所有人，除了 <@{ME}>", await self.run_cmd("remove", member=member))
        self.assertIn("本來就不在", await self.run_cmd("remove", member=member))
        self.assertIn("沒有任何人", await self.run_cmd("clear"))
        self.assertIn(f"追蹤名單：<@{ME}>", await self.run_cmd("add", member=member))
        self.assertIn("追蹤名單：所有人", await self.run_cmd("all"))
        self.assertIn("通知未開啟", await self.run_cmd("list"))

    async def test_hide_and_show(self):
        await self.run_cmd("hide")
        self.assertTrue(self.db.is_follow_hidden(G, FAN))
        self.assertIn("不被追蹤", await self.run_cmd("list"))
        await self.run_cmd("show")
        self.assertFalse(self.db.is_follow_hidden(G, FAN))
        self.assertNotIn("不被追蹤", await self.run_cmd("list"))

    async def test_adding_hidden_member_explains_why_nothing_arrives(self):
        self.db.set_follow_hidden(G, ME, True)
        member = MagicMock(id=ME, bot=False, mention=f"<@{ME}>")
        self.assertIn("對方設定了不被追蹤", await self.run_cmd("add", member=member))
        self.assertNotIn("對方設定了", await self.run_cmd("remove", member=member))

    async def test_cannot_follow_self_or_bot(self):
        for member in (MagicMock(id=FAN, bot=False), MagicMock(id=ME, bot=True)):
            self.assertIn("不能選擇", await self.run_cmd("add", member=member))

    def test_registered_for_everyone(self):
        group = bot.bot.tree.get_command("follow")
        self.assertIsNone(group.default_permissions)
        self.assertTrue(group.guild_only)
        self.assertEqual(sorted(c.name for c in group.commands), ["add", "all", "clear", "hide", "list", "off", "on", "remove", "show"])


if __name__ == "__main__":
    unittest.main()
