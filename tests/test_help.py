"""使用說明（/help 與面板按鈕）的測試。執行：python -m unittest discover tests"""
import os
import unittest
from unittest.mock import AsyncMock, MagicMock

# 必須在 import bot 之前設定，避免測試建立或寫入真正的資料庫檔案
os.environ["DB_PATH"] = ":memory:"
os.environ["TIMEZONE"] = "Asia/Taipei"

from discord import app_commands  # noqa: E402

import bot  # noqa: E402


def command_names(admin):
    """所有管理員（或一般）指令的完整名稱，不含 /help 自己。"""
    names = []
    for c in bot.bot.tree.get_commands():
        if c.name == "help" or bool(c.default_permissions) != admin:
            continue
        names += [f"`/{c.name} {s.name}`" for s in c.commands] if isinstance(c, app_commands.Group) else [f"`/{c.name}`"]
    return names


class HelpTest(unittest.IsolatedAsyncioTestCase):
    async def show(self, callback, admin):
        it = MagicMock()
        it.user.guild_permissions.manage_guild = admin
        it.response.send_message = AsyncMock()
        await callback(it)
        kwargs = it.response.send_message.call_args.kwargs
        self.assertTrue(kwargs["ephemeral"])
        return kwargs["embed"]

    async def test_member_sees_every_member_command_but_no_admin_ones(self):
        embed = await self.show(bot.help_cmd.callback, admin=False)
        text = "\n".join(f.value for f in embed.fields)
        for name in command_names(admin=False):
            self.assertIn(name, text)
        for name in command_names(admin=True):
            self.assertNotIn(name, text)

    async def test_admin_sees_everything_within_discord_limits(self):
        embed = await self.show(bot.help_cmd.callback, admin=True)
        text = "\n".join(f.value for f in embed.fields)
        for name in command_names(admin=False) + command_names(admin=True):
            self.assertIn(name, text)
        self.assertTrue(all(len(f.value) <= 1024 for f in embed.fields))
        self.assertLessEqual(len(embed), 6000)

    async def test_panel_button_shows_the_same_help(self):
        button = next(b for b in bot.PanelView().children if b.custom_id == "panel:help")
        self.assertEqual(
            (await self.show(button.callback, admin=False)).to_dict(),
            (await self.show(bot.help_cmd.callback, admin=False)).to_dict(),
        )


if __name__ == "__main__":
    unittest.main()
