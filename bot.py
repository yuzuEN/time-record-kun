"""Discord 語音頻道時間記錄機器人。"""
import asyncio
import csv
import io
import logging
import os
import time
from datetime import datetime, timedelta
from typing import Optional, Tuple, Union
from zoneinfo import ZoneInfo

import aiohttp
import discord
from discord import app_commands
from discord.ext import commands, tasks
from dotenv import load_dotenv

from charts import DayRow, render_heatmap, render_timeline
from db import Database
from stats import (
    aggregate, aggregate_by_channel, aggregate_by_user, clock_segments, day_start_ts, fmt_date, fmt_duration,
    parse_range,
)

load_dotenv()

TOKEN = os.getenv("DISCORD_TOKEN")
TZ = ZoneInfo(os.getenv("TIMEZONE", "Asia/Taipei"))
GUILD_ID = os.getenv("GUILD_ID")
DB_PATH = os.getenv("DB_PATH", "timerecord.db")
HEARTBEAT_SECONDS = 60
# 打卡面板超過幾小時沒按離開就自動結束計時（視為忘記按），0 表示不限制
PANEL_MAX_HOURS = float(os.getenv("PANEL_MAX_HOURS", "12"))
# 語音頻道進出時，打卡面板最多每幾秒更新一次，避免有人頻繁進出時一直編輯訊息而被限速
PANEL_REFRESH_SECONDS = 30
# 打卡後只有本人看得到的計時訊息，每幾秒更新一次
TIMER_UPDATE_SECONDS = 5
# Discord 只允許在按下按鈕後 15 分鐘內編輯這種訊息，所以在那之前停止更新，改請使用者按「繼續更新」
TIMER_LIFETIME_SECONDS = 14 * 60 + 30
# 每日排行榜遇到暫時性錯誤（被限速、Discord 伺服器錯誤、連線失敗）時，隔多久重試
REPORT_RETRY_SECONDS = 15 * 60
# 登入被 Discord 限速（429）時，第一次等多久再試，之後每次加倍，最多等到 LOGIN_RETRY_MAX_SECONDS
LOGIN_RETRY_SECONDS = 60
LOGIN_RETRY_MAX_SECONDS = 30 * 60
# 同一個人被「催讀書」後，多久內不能再被催，避免有人一直按按鈕洗 @
NUDGE_COOLDOWN_SECONDS = 5 * 60
# 沒有用 /nudge set 指定頻道時，發在面板頻道的催讀書訊息多久後自動刪除，讓打卡面板不會被訊息推上去
NUDGE_DELETE_AFTER_SECONDS = 60 * 60
# 催讀書文字裡的這個標記會換成對方已經休息多久
NUDGE_TIME_PLACEHOLDER = "{時間}"
# 催讀書的預設文字依對方目前的狀態而定；沒列出的類別會用「你已經<類別名稱> {時間} 了！還不讀書嗎」
NUDGE_CATEGORY_TEXTS = {
    "study": f"你已經讀書 {NUDGE_TIME_PLACEHOLDER} 了！繼續加油，不要停",
    "minecraft": f"你已經玩 Minecraft {NUDGE_TIME_PLACEHOLDER} 了！還不讀書嗎",
}
NUDGE_LEFT_TEXT = f"你已經離開 {NUDGE_TIME_PLACEHOLDER} 了！還不讀書嗎"
NUDGE_NO_TIME_TEXT = "你現在沒有在計時！還不讀書嗎"
# 不知道對方的時間時，自訂文字裡的標記換成這個
NUDGE_UNKNOWN_TIME = "一段時間"
NUDGE_MAX_LENGTH = 200
# 同一類別結束後，多久內再開始不重複發「已開始讀書」通知（換頻道、斷線重連、短暫離開）
FOLLOW_QUIET_SECONDS = 10 * 60

# 類別代碼 -> (emoji, 顯示名稱)
CATEGORIES = {
    "study": ("📚", "讀書"),
    "rest": ("☕", "休息"),
    "eat": ("🍚", "吃飯"),
    "work": ("💼", "工作"),
    "minecraft": ("⛏️", "Minecraft"),
}
# 每日排行榜與各統計的「合計」只計算這些類別的時數（休息、吃飯、Minecraft 只單獨列出，不計入合計）
REPORT_CATEGORIES = ("study", "work")
TOTAL_LABEL = "⏱️ 合計（讀書＋工作）"
CATEGORY_CHOICES =[app_commands.Choice(name=f"{e} {n}", value=k) for k, (e, n) in CATEGORIES.items()]
# /heatmap 顯示幾週（約半年）
HEATMAP_WEEKS = 26
# 打卡面板上的區域：類別代碼 -> 區域名稱（依按鈕順序，不含 Minecraft）
PANEL_ZONES = {"work": "工作室", "study": "讀書室", "rest": "休息區", "eat": "吃飯區"}
# /add 手動補登的時段不屬於任何頻道，channel_id 存成這個值
MANUAL_CHANNEL_ID = 0

log = logging.getLogger("timerecord")


def cat_label(category: str) -> str:
    emoji, name = CATEGORIES.get(category, ("❔", category))
    return f"{emoji} {name}"


def zone_label(category: str) -> str:
    return f"{CATEGORIES[category][0]} {PANEL_ZONES.get(category, CATEGORIES[category][1])}"


def counted_total(totals: dict) -> int:
    """{類別: 秒數} 中計入合計的秒數。"""
    return sum(totals.get(cat, 0) for cat in REPORT_CATEGORIES)


def where_label(source: str, category: str, channel_id: int) -> str:
    """時段發生在哪裡：語音頻道顯示頻道連結，面板打卡與手動補登另外標示。"""
    if source == "button":
        return f"{PANEL_ZONES.get(category, category)}（面板）"
    if source == "manual":
        return "手動補登"
    return f"<#{channel_id}>"


def fmt_clock(ts: int) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%H:%M:%S")


def local_now() -> datetime:
    return datetime.now(TZ)


def parse_minute(text: str) -> Optional[int]:
    """把 "HH:MM" 轉成午夜後第幾分鐘；格式不對回傳 None。"""
    try:
        t = datetime.strptime(text.strip(), "%H:%M")
    except ValueError:
        return None
    return t.hour * 60 + t.minute


def fmt_minute(minute: int) -> str:
    return f"{minute // 60:02d}:{minute % 60:02d}"


def build_daily_report(db: Database, guild_id: int, day, now: int) -> discord.Embed:
    """某一天全伺服器的排行榜：只計算 REPORT_CATEGORIES 的時數，依總時數排序，列出每個人各類別各待多久。"""
    start = day_start_ts(day, TZ)
    end = min(day_start_ts(day + timedelta(days=1), TZ), now)
    by_user = aggregate_by_user(db.query_sessions(guild_id, None, start, end), start, end, now)
    counted = {uid: {cat: totals.get(cat, 0) for cat in REPORT_CATEGORIES} for uid, totals in by_user.items()}
    ranking = sorted(
        ((uid, totals, sum(totals.values())) for uid, totals in counted.items() if sum(totals.values())),
        key=lambda x: x[2],
        reverse=True,
    )

    medals = ["🥇", "🥈", "🥉"]
    lines = []
    for i, (uid, totals, total) in enumerate(ranking):
        parts = [f"{CATEGORIES[cat][0]} {fmt_duration(totals[cat])}" for cat in REPORT_CATEGORIES if totals[cat]]
        line = f"{medals[i] if i < 3 else f'`#{i + 1}`'} <@{uid}>　**{fmt_duration(total)}**\n　" + "　".join(parts)
        if sum(len(l) + 1 for l in lines) + len(line) > 3900:
            lines.append(f"…還有 {len(ranking) - i} 人")
            break
        lines.append(line)

    embed = discord.Embed(
        title=f"🏆 {fmt_date(day)} 每日排行榜",
        description="\n".join(lines) if lines else "這天沒有任何人進入讀書或工作頻道",
        color=0xF1C40F,
    )
    grand = {cat: sum(t[cat] for _, t, _ in ranking) for cat in REPORT_CATEGORIES}
    for cat in REPORT_CATEGORIES:
        embed.add_field(name=cat_label(cat), value=fmt_duration(grand[cat]), inline=True)
    embed.set_footer(text=f"共 {len(ranking)} 人・時區 {TZ.key}")
    return embed


def build_panel_embed(db: Database, guild_id: int) -> discord.Embed:
    """打卡面板：列出每個區域目前有誰、從什麼時候開始。<t:...:R> 由 Discord 客戶端自動更新，不需要一直編輯訊息。"""
    embed = discord.Embed(
        title="⏱️ 打卡面板",
        description="按下按鈕進入區域開始計時，換區直接按另一個，結束時按「離開」。\n"
                    "打卡後會有只有你看得到的計時訊息；關掉了的話，再按一次目前所在的區域就會重新顯示。🎧 表示在語音頻道裡。\n"
                    "想提醒別人讀書？按「催讀書」選擇成員，機器人會 @ 對方。",
        color=0x5865F2,
    )
    sessions = db.get_guild_open_sessions(guild_id)
    for cat in PANEL_ZONES:
        here = [s for s in sessions if s["category"] == cat]
        lines = []
        for i, s in enumerate(here):
            icon = "🎧 " if s["source"] == "voice" else ""
            line = f"{icon}<@{s['user_id']}>　<t:{s['join_ts']}:R>"
            if sum(len(l) + 1 for l in lines) + len(line) > 950:
                lines.append(f"…還有 {len(here) - i} 人")
                break
            lines.append(line)
        embed.add_field(name=f"{zone_label(cat)}（{len(here)}）", value="\n".join(lines) or "—", inline=True)
    if PANEL_MAX_HOURS > 0:
        embed.set_footer(text=f"超過 {PANEL_MAX_HOURS:g} 小時沒按離開會自動結束計時・人在追蹤的語音頻道裡時以語音頻道為準")
    return embed


async def send_report(channel, embed: discord.Embed) -> None:
    if isinstance(channel, discord.ForumChannel):
        # 論壇頻道：每天開一篇貼文，大家可以在底下留言
        await channel.create_thread(name=embed.title, embed=embed, allowed_mentions=discord.AllowedMentions.none())
    else:
        await channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())


class TimeRecordBot(commands.Bot):
    def __init__(self):
        intents = discord.Intents.default()  # 已包含 guilds 與 voice_states，不需要特權 intent
        super().__init__(command_prefix=commands.when_mentioned, intents=intents)
        self.db = Database(DB_PATH)
        # 在心跳開始覆寫之前，先記下上次關機前最後存活的時間
        last_alive = self.db.get_meta("last_alive")
        self.prev_alive = int(last_alive) if last_alive else None
        self.reconciled = False
        self.report_retry_at = {}  # guild_id -> 每日排行榜下次可以重試的時間
        self.panel_refreshed_at = {}  # guild_id -> 打卡面板上次更新的時間（time.monotonic）
        self.panel_refresh_tasks = {}  # guild_id -> 等待中的面板更新
        self.panel_timers = {}  # (guild_id, user_id) -> (更新計時訊息的 task, 該訊息所屬的互動)
        self.follow_tasks = set()  # 發送中的「已開始讀書」通知，保留參照避免 task 被回收
        self.nudged_at = {}  # (guild_id, user_id) -> 上次被催讀書的時間

    async def setup_hook(self):
        if GUILD_ID:
            guild = discord.Object(id=int(GUILD_ID))
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
        else:
            await self.tree.sync()
        self.add_view(PanelView())  # 讓機器人重啟前發出的打卡面板按鈕繼續有效
        self.add_view(TimerView())
        self.heartbeat.start()

    @tasks.loop(seconds=HEARTBEAT_SECONDS)
    async def heartbeat(self):
        now = int(time.time())
        self.db.set_meta("last_alive", str(now))
        if self.is_ready():
            if PANEL_MAX_HOURS > 0:
                try:
                    for guild_id in self.db.close_stale_button_sessions(now, int(PANEL_MAX_HOURS * 3600)):
                        await self.refresh_panel(guild_id)
                except Exception:
                    log.exception("結束逾時的打卡時段失敗")
            try:
                await self.post_daily_reports()
            except Exception:
                log.exception("每日排行榜發送失敗")  # 不讓例外中斷心跳

    async def post_daily_reports(self):
        """每天到了設定的時間，就把前一天的排行榜貼到設定的頻道。機器人在那時離線的話，會在下次啟動時補發。"""
        now_dt = local_now()
        today = now_dt.date()
        minute = now_dt.hour * 60 + now_dt.minute
        now = int(time.time())
        for row in self.db.get_report_settings():
            if row["report_last"] and row["report_last"] >= today.isoformat():
                continue
            if minute < row["report_time"]:
                continue
            if self.report_retry_at.get(row["guild_id"], 0) > now:
                continue
            # 先標記為已處理，權限等永久性錯誤不每分鐘重試，避免不斷洗 log
            self.db.set_report_last(row["guild_id"], today.isoformat())
            channel = self.get_channel(row["report_channel_id"])
            if channel is None:
                log.warning("找不到每日排行榜頻道 %s（伺服器 %s）", row["report_channel_id"], row["guild_id"])
                continue
            embed = build_daily_report(self.db, row["guild_id"], today - timedelta(days=1), now)
            try:
                await send_report(channel, embed)
            except discord.HTTPException as e:
                if e.status == 429 or e.status >= 500:
                    self.schedule_report_retry(row, now, e)
                else:
                    log.exception("無法在頻道 %s 發送每日排行榜", channel.id)
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                self.schedule_report_retry(row, now, e)
            else:
                self.report_retry_at.pop(row["guild_id"], None)

    def schedule_report_retry(self, row, now: int, error: Exception) -> None:
        """暫時性錯誤：把已處理日期改回去，過一段時間再重試（重啟後也會補發）。"""
        self.db.set_report_last(row["guild_id"], row["report_last"])
        self.report_retry_at[row["guild_id"]] = now + REPORT_RETRY_SECONDS
        log.warning(
            "每日排行榜暫時無法發送到頻道 %s（%s），%d 分鐘後重試",
            row["report_channel_id"], error, REPORT_RETRY_SECONDS // 60,
        )

    async def refresh_panel(self, guild_id: int):
        """更新伺服器打卡面板上每個區域的名單。"""
        panel = self.db.get_panel(guild_id)
        if panel is None:
            return
        self.panel_refreshed_at[guild_id] = time.monotonic()
        message = self.get_partial_messageable(panel["channel_id"]).get_partial_message(panel["message_id"])
        try:
            # 連按鈕一起更新，舊版發佈的面板不用重新 /panel 也會出現新按鈕
            await message.edit(embed=build_panel_embed(self.db, guild_id), view=PanelView())
        except discord.NotFound:
            self.db.clear_panel(guild_id)  # 面板訊息被刪掉了
        except discord.HTTPException:
            log.exception("無法更新打卡面板（伺服器 %s）", guild_id)

    def request_panel_refresh(self, guild_id: int) -> None:
        """排程更新打卡面板：距離上次更新不到 PANEL_REFRESH_SECONDS 就等到時間到，期間的變動合併成一次。"""
        if guild_id in self.panel_refresh_tasks:
            return
        wait = self.panel_refreshed_at.get(guild_id, float("-inf")) + PANEL_REFRESH_SECONDS - time.monotonic()
        self.panel_refresh_tasks[guild_id] = asyncio.create_task(self._delayed_panel_refresh(guild_id, max(wait, 0)))

    async def _delayed_panel_refresh(self, guild_id: int, wait: float) -> None:
        try:
            await asyncio.sleep(wait)
        finally:
            self.panel_refresh_tasks.pop(guild_id, None)  # 更新途中的新變動會再排一次
        await self.refresh_panel(guild_id)

    def is_new_start(self, guild_id: int, user_id: int, category: str, now: int) -> bool:
        """現在開始這個類別算不算「剛開始」讀書/工作。要在寫入新時段之前呼叫。"""
        if category not in REPORT_CATEGORIES:
            return False
        last = self.db.get_last_active_ts(guild_id, user_id, category, now)
        return last is None or now - last >= FOLLOW_QUIET_SECONDS

    def notify_followers(self, guild: discord.Guild, member: Union[discord.Member, discord.User], category: str) -> None:
        """在背景私訊所有追蹤 member 的人，不耽誤按鈕回覆。"""
        followers = self.db.get_followers(guild.id, member.id)
        if followers:
            task = asyncio.create_task(self._send_follow_notifications(guild, member, category, followers))
            self.follow_tasks.add(task)
            task.add_done_callback(self.follow_tasks.discard)

    async def _send_follow_notifications(self, guild, member, category: str, followers) -> None:
        emoji, name = CATEGORIES[category]
        text = (
            f"{emoji} **{discord.utils.escape_markdown(member.display_name)}** 已開始{name}！"
            f"（{discord.utils.escape_markdown(guild.name)}）"
        )
        for user_id in followers:
            try:
                # 沒有開啟成員 intent，快取不完整，所以直接向 Discord 確認對方還在伺服器裡
                follower = guild.get_member(user_id) or await guild.fetch_member(user_id)
                await follower.send(text)
            except (discord.NotFound, discord.Forbidden):
                # 已離開伺服器或關閉私訊：直接關掉通知，避免每次都送出注定失敗的請求
                log.info("無法私訊 %s，已關閉對方在伺服器 %s 的開始讀書通知", user_id, guild.id)
                self.db.set_follow_enabled(guild.id, user_id, False)
            except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError) as e:
                log.warning("開始讀書通知發送給 %s 失敗：%s", user_id, e)

    async def on_ready(self):
        log.info("已登入為 %s (id=%s)", self.user, self.user.id)
        if not self.reconciled:
            self.reconciled = True
            self.reconcile()
            for guild in self.guilds:
                await self.refresh_panel(guild.id)  # 離線期間語音頻道裡的人可能變了

    def reconcile(self) -> None:
        """啟動時校正：機器人離線期間可能漏掉的進出事件。"""
        now = int(time.time())
        cutoff = min(self.prev_alive or now, now)

        # 1) 未結束的語音時段：若使用者已不在該頻道，就以最後存活時間結束（面板打卡不受語音狀態影響）
        for s in self.db.get_open_sessions():
            if s["source"] == "button":
                continue
            guild = self.get_guild(s["guild_id"])
            member = guild.get_member(s["user_id"]) if guild else None
            voice_channel = member.voice.channel if member and member.voice else None
            if voice_channel is None or voice_channel.id != s["channel_id"]:
                self.db.close_session(s["id"], cutoff)

        # 2) 目前已在追蹤頻道內但沒有語音時段的人，從現在開始記錄（語音頻道優先於面板打卡）
        for guild in self.guilds:
            for channel_id, category in self.db.list_channels(guild.id):
                channel = guild.get_channel(channel_id)
                if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                    continue
                for m in channel.members:
                    if m.bot:
                        continue
                    current = self.db.get_open_session(guild.id, m.id)
                    if current is not None and current["source"] == "voice":
                        continue
                    self.db.close_user_sessions(guild.id, m.id, now, source="button")
                    self.db.open_session(guild.id, m.id, channel.id, category, now)
        log.info("啟動校正完成")

    async def on_voice_state_update(self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
        if member.bot or before.channel == after.channel:
            return  # 靜音、開關鏡頭等狀態變化不算進出
        now = int(time.time())
        guild_id = member.guild.id
        panel_changed = False
        if before.channel is not None:
            if self.db.close_user_sessions(guild_id, member.id, now, source="voice"):
                panel_changed |= self.db.get_category(guild_id, before.channel.id) in PANEL_ZONES
        if after.channel is not None:
            category = self.db.get_category(guild_id, after.channel.id)
            if category:
                # 語音頻道優先：進入追蹤中的語音頻道就結束面板打卡，避免重複計時
                panel_changed |= bool(self.db.close_user_sessions(guild_id, member.id, now, source="button"))
                panel_changed |= category in PANEL_ZONES
                new_start = self.is_new_start(guild_id, member.id, category, now)
                self.db.open_session(guild_id, member.id, after.channel.id, category, now)
                if new_start:
                    self.notify_followers(member.guild, member, category)
        if panel_changed:
            self.request_panel_refresh(guild_id)


bot = TimeRecordBot()


# ================= 管理指令 =================

@bot.tree.command(name="setup", description="把語音頻道設定為某個類別（讀書/休息/吃飯/工作/Minecraft）")
@app_commands.describe(channel="要追蹤的語音頻道", category="頻道類別")
@app_commands.choices(category=CATEGORY_CHOICES)
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def setup_cmd(interaction: discord.Interaction, channel: discord.VoiceChannel, category: app_commands.Choice[str]):
    bot.db.set_channel(interaction.guild_id, channel.id, category.value)
    # 頻道裡已經有人的話，以新類別重新開始計時
    now = int(time.time())
    panel_changed = False
    for m in channel.members:
        if not m.bot:
            panel_changed = True
            bot.db.close_user_sessions(interaction.guild_id, m.id, now)
            bot.db.open_session(interaction.guild_id, m.id, channel.id, category.value, now)
    await interaction.response.send_message(f"✅ 已將 {channel.mention} 設定為 **{cat_label(category.value)}**")
    if panel_changed:
        bot.request_panel_refresh(interaction.guild_id)


@bot.tree.command(name="unset", description="停止追蹤某個語音頻道")
@app_commands.describe(channel="要取消追蹤的語音頻道")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def unset_cmd(interaction: discord.Interaction, channel: discord.VoiceChannel):
    if bot.db.unset_channel(interaction.guild_id, channel.id):
        bot.db.close_channel_sessions(interaction.guild_id, channel.id, int(time.time()))
        await interaction.response.send_message(f"🗑️ 已停止追蹤 {channel.mention}")
        bot.request_panel_refresh(interaction.guild_id)
    else:
        await interaction.response.send_message(f"{channel.mention} 本來就沒有被追蹤", ephemeral=True)


class ConfirmDeleteView(discord.ui.View):
    def __init__(self, guild_id: int, target: discord.Member, start: int, end: int):
        super().__init__(timeout=60)
        self.guild_id, self.target, self.start, self.end = guild_id, target, start, end
        self.interaction: Optional[discord.Interaction] = None  # 送出確認訊息的那次互動，逾時時用來編輯訊息

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.interaction:
            try:
                await self.interaction.edit_original_response(content="⌛ 已逾時，沒有刪除任何紀錄。請重新執行 `/delete`。", view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="確認刪除", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        count = bot.db.delete_range(self.guild_id, self.target.id, self.start, self.end)
        log.info(
            "%s 刪除了 %s 在 %s ~ %s 的紀錄（%d 個時段）",
            interaction.user, self.target, self.start, self.end, count,
        )
        await interaction.response.edit_message(content=f"🗑️ 已刪除，共影響 {count} 個時段。", view=None)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="已取消，沒有刪除任何紀錄。", view=None)


@bot.tree.command(name="delete", description="刪除某成員在指定時間段的紀錄（例如忘記退出語音頻道）")
@app_commands.describe(
    member="要修正紀錄的成員",
    date="開始日期，格式 YYYY-MM-DD",
    start="開始時間，格式 HH:MM 或 HH:MM:SS",
    end="結束時間，格式 HH:MM 或 HH:MM:SS（比開始時間早則視為隔天）",
)
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def delete_cmd(interaction: discord.Interaction, member: discord.Member, date: str, start: str, end: str):
    try:
        start_ts, end_ts = parse_range(date, start, end, TZ)
    except ValueError:
        await interaction.response.send_message("格式錯誤，或開始與結束時間相同。日期用 `YYYY-MM-DD`，時間用 `HH:MM` 或 `HH:MM:SS`，例如 `2026-10-04` `21:50:08` `21:51`", ephemeral=True)
        return

    now = int(time.time())
    end_ts = min(end_ts, now)
    if start_ts >= end_ts:
        await interaction.response.send_message("開始時間必須早於現在", ephemeral=True)
        return

    sessions = bot.db.query_sessions(interaction.guild_id, member.id, start_ts, end_ts)
    removed = sum(aggregate_by_user(sessions, start_ts, end_ts, now).get(member.id, {}).values())
    if not removed:
        await interaction.response.send_message("這段時間沒有任何紀錄", ephemeral=True)
        return

    range_txt = f"{datetime.fromtimestamp(start_ts, TZ):%m/%d %H:%M:%S} → {datetime.fromtimestamp(end_ts, TZ):%m/%d %H:%M:%S}"
    view = ConfirmDeleteView(interaction.guild_id, member, start_ts, end_ts)
    view.interaction = interaction
    await interaction.response.send_message(
        f"⚠️ 即將刪除 **{member.display_name}** 在 `{range_txt}` 的紀錄，"
        f"共 **{fmt_duration(removed)}**（{len(sessions)} 個時段）。此動作無法復原，確定嗎？",
        view=view,
        ephemeral=True,
    )


class ConfirmAddView(discord.ui.View):
    def __init__(self, guild_id: int, target: discord.Member, category: str, start: int, end: int):
        super().__init__(timeout=60)
        self.guild_id, self.target, self.category, self.start, self.end = guild_id, target, category, start, end
        self.interaction: Optional[discord.Interaction] = None  # 送出確認訊息的那次互動，逾時時用來編輯訊息

    async def on_timeout(self):
        for item in self.children:
            item.disabled = True
        if self.interaction:
            try:
                await self.interaction.edit_original_response(content="⌛ 已逾時，沒有補登任何紀錄。請重新執行 `/add`。", view=self)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="確認補登", style=discord.ButtonStyle.success)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        # 等待確認的期間可能有新紀錄（例如對方剛好進了語音頻道），再檢查一次
        if bot.db.query_sessions(self.guild_id, self.target.id, self.start, self.end):
            await interaction.response.edit_message(content="這段時間剛剛有了新的紀錄，沒有補登。請重新執行 `/add`。", view=None)
            return
        bot.db.add_session(
            self.guild_id, self.target.id, MANUAL_CHANNEL_ID, self.category, self.start, self.end, source="manual"
        )
        log.info(
            "%s 幫 %s 補登了 %s ~ %s 的 %s 紀錄",
            interaction.user, self.target, self.start, self.end, self.category,
        )
        await interaction.response.edit_message(content=f"✅ 已補登 {fmt_duration(self.end - self.start)}。", view=None)

    @discord.ui.button(label="取消", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await interaction.response.edit_message(content="已取消，沒有補登任何紀錄。", view=None)


@bot.tree.command(name="add", description="手動補登某成員在指定時間段的紀錄（例如機器人離線期間）")
@app_commands.describe(
    member="要補登紀錄的成員",
    category="這段時間在做什麼",
    date="開始日期，格式 YYYY-MM-DD",
    start="開始時間，格式 HH:MM 或 HH:MM:SS",
    end="結束時間，格式 HH:MM 或 HH:MM:SS（比開始時間早則視為隔天）",
)
@app_commands.choices(category=CATEGORY_CHOICES)
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def add_cmd(
    interaction: discord.Interaction,
    member: discord.Member,
    category: app_commands.Choice[str],
    date: str,
    start: str,
    end: str,
):
    try:
        start_ts, end_ts = parse_range(date, start, end, TZ)
    except ValueError:
        await interaction.response.send_message("格式錯誤，或開始與結束時間相同。日期用 `YYYY-MM-DD`，時間用 `HH:MM` 或 `HH:MM:SS`，例如 `2026-10-04` `21:50:08` `21:51`", ephemeral=True)
        return
    if end_ts > int(time.time()):
        await interaction.response.send_message("結束時間不能晚於現在", ephemeral=True)
        return

    overlap = bot.db.query_sessions(interaction.guild_id, member.id, start_ts, end_ts)
    if overlap:
        lines = [
            f"{CATEGORIES.get(s['category'], ('❔',))[0]} {where_label(s['source'], s['category'], s['channel_id'])}　"
            f"`{fmt_clock(s['join_ts'])} → {fmt_clock(s['leave_ts']) if s['leave_ts'] is not None else '進行中'}`"
            for s in overlap[:10]
        ]
        await interaction.response.send_message(
            f"這段時間已經有 {len(overlap)} 段紀錄，為了避免重複計算沒有補登。請縮短補登的時間，"
            "或先用 `/delete` 刪掉這段時間的紀錄：\n" + "\n".join(lines),
            ephemeral=True,
        )
        return

    range_txt = f"{datetime.fromtimestamp(start_ts, TZ):%m/%d %H:%M:%S} → {datetime.fromtimestamp(end_ts, TZ):%m/%d %H:%M:%S}"
    view = ConfirmAddView(interaction.guild_id, member, category.value, start_ts, end_ts)
    view.interaction = interaction
    await interaction.response.send_message(
        f"即將幫 **{member.display_name}** 補登 `{range_txt}` 的 **{cat_label(category.value)}**，"
        f"共 **{fmt_duration(end_ts - start_ts)}**。確定嗎？",
        view=view,
        ephemeral=True,
    )


@bot.tree.command(name="channels", description="列出目前追蹤中的語音頻道")
@app_commands.guild_only()
async def channels_cmd(interaction: discord.Interaction):
    rows = bot.db.list_channels(interaction.guild_id)
    if not rows:
        await interaction.response.send_message("目前沒有追蹤任何頻道，請管理員使用 `/setup` 設定。", ephemeral=True)
        return
    lines = [f"{cat_label(cat)} → <#{cid}>" for cid, cat in rows]
    embed = discord.Embed(title="🎧 追蹤中的語音頻道", description="\n".join(lines), color=0x5865F2)
    await interaction.response.send_message(embed=embed)


PRIVACY_LABELS = {
    "public": "🌐 公開：所有人都能查詢所有人的時間",
    "private": "🔒 私人：只能查詢自己的時間（管理員可以查詢所有人）",
}


@bot.tree.command(name="privacy", description="設定成員能不能查詢別人的時間（不填則顯示目前設定）")
@app_commands.describe(mode="查詢權限")
@app_commands.choices(mode=[app_commands.Choice(name=label, value=key) for key, label in PRIVACY_LABELS.items()])
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def privacy_cmd(interaction: discord.Interaction, mode: Optional[app_commands.Choice[str]] = None):
    if mode is None:
        current = bot.db.get_privacy(interaction.guild_id)
        await interaction.response.send_message(f"目前的查詢權限：{PRIVACY_LABELS[current]}", ephemeral=True)
        return
    bot.db.set_privacy(interaction.guild_id, mode.value)
    await interaction.response.send_message(f"✅ 查詢權限已設定為 {PRIVACY_LABELS[mode.value]}")


report_group = app_commands.Group(
    name="report",
    description="每天在指定時間自動公告前一天的排行榜",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


@report_group.command(name="set", description="設定每日排行榜要公告在哪個頻道、每天幾點公告")
@app_commands.rename(at="time")
@app_commands.describe(
    channel="公告用的文字、公告或論壇頻道（論壇頻道會每天開一篇新貼文）",
    at="每天公告的時間，格式 HH:MM（預設 00:00）",
)
async def report_set_cmd(
    interaction: discord.Interaction,
    channel: Union[discord.TextChannel, discord.ForumChannel],
    at: str = "00:00",
):
    minute = parse_minute(at)
    if minute is None:
        await interaction.response.send_message("時間格式錯誤，請用 HH:MM，例如 `08:00` 或 `23:30`。", ephemeral=True)
        return
    is_forum = isinstance(channel, discord.ForumChannel)
    if is_forum and channel.is_media():
        await interaction.response.send_message("不支援媒體頻道，請改用文字、公告或論壇頻道。", ephemeral=True)
        return
    if is_forum and channel.flags.require_tag:
        await interaction.response.send_message(
            f"{channel.mention} 要求發文必須選標籤，機器人無法發文，請先在頻道設定關閉「發文時需要標籤」。", ephemeral=True
        )
        return
    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        action = "發佈貼文" if is_forum else "發送訊息"
        await interaction.response.send_message(
            f"機器人在 {channel.mention} 沒有「檢視頻道」「{action}」「嵌入連結」權限，請先調整頻道權限。", ephemeral=True
        )
        return
    # 今天的公告時間還沒到就從今天開始公告，已經過了就從明天開始，避免設定後立刻補發
    now_dt = local_now()
    started = now_dt.hour * 60 + now_dt.minute >= minute
    last = now_dt.date() if started else now_dt.date() - timedelta(days=1)
    bot.db.set_report_channel(interaction.guild_id, channel.id, last.isoformat(), minute)
    first = "明天" if started else "今天"
    await interaction.response.send_message(
        f"✅ 每天 {fmt_minute(minute)} 會在 {channel.mention} 公告前一天的排行榜（第一次是{first} {fmt_minute(minute)}）"
    )


@report_group.command(name="off", description="關閉每日排行榜公告")
async def report_off_cmd(interaction: discord.Interaction):
    bot.db.set_report_channel(interaction.guild_id, None)
    await interaction.response.send_message("🔕 已關閉每日排行榜公告")


@report_group.command(name="preview", description="預覽某天的每日排行榜，預設今天到目前為止（只有自己看得到）")
@app_commands.describe(date="日期，格式 YYYY-MM-DD，預設今天")
async def report_preview_cmd(interaction: discord.Interaction, date: Optional[str] = None):
    today = local_now().date()
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date() if date else today
    except ValueError:
        await interaction.response.send_message("日期格式錯誤，請使用 `YYYY-MM-DD`，例如 `2026-09-29`", ephemeral=True)
        return
    if day > today:
        await interaction.response.send_message("不能預覽未來的日期。", ephemeral=True)
        return
    embed = build_daily_report(bot.db, interaction.guild_id, day, int(time.time()))
    await interaction.response.send_message(embed=embed, ephemeral=True)


@report_group.command(name="post", description="手動在公告頻道發佈某天的每日排行榜，例如補發或重發")
@app_commands.describe(date="日期，格式 YYYY-MM-DD，必須是今天以前")
async def report_post_cmd(interaction: discord.Interaction, date: str):
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date()
    except ValueError:
        await interaction.response.send_message("日期格式錯誤，請使用 `YYYY-MM-DD`，例如 `2026-09-29`", ephemeral=True)
        return
    if day >= local_now().date():
        await interaction.response.send_message(
            "只能發佈已經結束的日子；想看今天到目前為止的排行榜，請用 `/report preview`。", ephemeral=True
        )
        return
    channel_id = bot.db.get_report_channel(interaction.guild_id)
    channel = bot.get_channel(channel_id) if channel_id else None
    if channel is None:
        await interaction.response.send_message("還沒設定公告頻道，或頻道已不存在，請先用 `/report set` 設定。", ephemeral=True)
        return
    embed = build_daily_report(bot.db, interaction.guild_id, day, int(time.time()))
    try:
        await send_report(channel, embed)
    except discord.HTTPException:
        log.exception("無法在頻道 %s 發送每日排行榜", channel.id)
        await interaction.response.send_message(f"無法在 {channel.mention} 發佈，請檢查機器人的頻道權限。", ephemeral=True)
        return
    await interaction.response.send_message(f"✅ 已在 {channel.mention} 發佈 {fmt_date(day)} 的排行榜", ephemeral=True)


bot.tree.add_command(report_group)


nudge_group = app_commands.Group(
    name="nudge",
    description="設定打卡面板的「催讀書」訊息要發在哪個頻道",
    guild_only=True,
    default_permissions=discord.Permissions(manage_guild=True),
)


@nudge_group.command(name="set", description="把催讀書訊息發到指定的文字頻道，避免把打卡面板洗上去")
@app_commands.describe(channel="要發送催讀書訊息的文字頻道")
async def nudge_set_cmd(interaction: discord.Interaction, channel: discord.TextChannel):
    perms = channel.permissions_for(interaction.guild.me)
    if not (perms.view_channel and perms.send_messages):
        await interaction.response.send_message(
            f"機器人在 {channel.mention} 沒有「檢視頻道」「發送訊息」權限，請先調整頻道權限。", ephemeral=True
        )
        return
    bot.db.set_nudge_channel(interaction.guild_id, channel.id)
    await interaction.response.send_message(f"✅ 催讀書訊息之後會發在 {channel.mention}", ephemeral=True)


@nudge_group.command(name="off", description="取消指定頻道，催讀書訊息改回發在打卡面板的頻道")
async def nudge_off_cmd(interaction: discord.Interaction):
    bot.db.set_nudge_channel(interaction.guild_id, None)
    await interaction.response.send_message(
        f"✅ 催讀書訊息改回發在打卡面板的頻道，{NUDGE_DELETE_AFTER_SECONDS // 3600} 小時後自動刪除", ephemeral=True
    )


bot.tree.add_command(nudge_group)


# ================= 打卡面板 =================

def get_panel_session(guild_id: int, user_id: int):
    """某人目前用面板打卡的時段；沒有計時或是在語音頻道計時則為 None。"""
    current = bot.db.get_open_session(guild_id, user_id)
    return current if current is not None and current["source"] == "button" else None


def timer_text(session, now: int, note: str = "", paused: bool = False) -> str:
    join = session["join_ts"]
    if paused:
        # 這之後無法再編輯訊息，改用 Discord 客戶端會自動更新的相對時間，避免留下停住的秒數
        return (
            f"⏸️ 你正在 **{zone_label(session['category'])}**，從 <t:{join}:T> 開始（<t:{join}:R>），計時仍在進行\n"
            "Discord 限制這則訊息最多更新 15 分鐘，按「繼續更新」可以再顯示到秒。" + note
        )
    return (
        f"⏱️ 你正在 **{zone_label(session['category'])}**，已經 **{fmt_duration(now - join)}**"
        f"（從 <t:{join}:T> 開始）{note}"
    )


async def stop_panel_timer(guild_id: int, user_id: int) -> None:
    """停止更新並刪除某人的計時訊息。"""
    task, interaction = bot.panel_timers.pop((guild_id, user_id), (None, None))
    if task is None:
        return
    task.cancel()
    await delete_timer_message(interaction)


async def delete_timer_message(interaction: discord.Interaction) -> None:
    try:
        await interaction.delete_original_response()
    except (discord.HTTPException, aiohttp.ClientError, asyncio.TimeoutError):
        pass  # 使用者可能已經自己關掉訊息


def start_panel_timer(interaction: discord.Interaction, note: str = "") -> None:
    """開始定時更新 interaction 的回覆。呼叫前要先處理掉舊的計時訊息。"""
    key = (interaction.guild_id, interaction.user.id)
    old_task, _ = bot.panel_timers.pop(key, (None, None))
    if old_task is not None:
        old_task.cancel()
    bot.panel_timers[key] = (asyncio.create_task(run_panel_timer(interaction, note)), interaction)


async def run_panel_timer(interaction: discord.Interaction, note: str) -> None:
    key = (interaction.guild_id, interaction.user.id)
    stop_at = int(time.time()) + TIMER_LIFETIME_SECONDS
    try:
        while True:
            await asyncio.sleep(TIMER_UPDATE_SECONDS)
            # 每次都重查，進入語音頻道、逾時自動結束或管理員刪除紀錄時也會跟著消失
            session = get_panel_session(*key)
            if session is None:
                await delete_timer_message(interaction)
                return
            now = int(time.time())
            paused = now >= stop_at
            try:
                await interaction.edit_original_response(content=timer_text(session, now, note, paused))
            except discord.HTTPException as e:
                if e.status != 429 and e.status < 500:
                    return  # 訊息已經不存在，或不能再編輯
            except (aiohttp.ClientError, asyncio.TimeoutError):
                pass  # 暫時連不上，下次再試
            if paused:
                return
    finally:
        # 可能已經換成新的計時訊息，只清掉自己的
        if bot.panel_timers.get(key, (None,))[0] is asyncio.current_task():
            del bot.panel_timers[key]


class TimerView(discord.ui.View):
    """計時訊息的按鈕。custom_id 固定，機器人重啟後按一下就能接著更新。"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="繼續更新", emoji="🔄", style=discord.ButtonStyle.secondary, custom_id="timer:resume")
    async def resume(self, interaction: discord.Interaction, button: discord.ui.Button):
        session = get_panel_session(interaction.guild_id, interaction.user.id)
        if session is None:
            await interaction.response.edit_message(content="這次計時已經結束了。", view=None)
            return
        await interaction.response.edit_message(content=timer_text(session, int(time.time())), view=self)
        start_panel_timer(interaction)  # 用這次點擊重新取得 15 分鐘的編輯期限


async def panel_enter(interaction: discord.Interaction, category: str):
    """按下區域按鈕：開始在該區計時；已在別區就換過去。"""
    guild_id, user = interaction.guild_id, interaction.user
    now = int(time.time())
    current = bot.db.get_open_session(guild_id, user.id)
    if current is not None and current["source"] == "voice":
        await interaction.response.send_message(
            f"你正在語音頻道 <#{current['channel_id']}>（{cat_label(current['category'])}）計時，"
            "離開語音頻道後才能用面板打卡。",
            ephemeral=True,
        )
        return
    if current is not None and current["category"] == category:
        await interaction.response.send_message(timer_text(current, now), view=TimerView(), ephemeral=True)
        await stop_panel_timer(guild_id, user.id)
        start_panel_timer(interaction)
        return

    new_start = bot.is_new_start(guild_id, user.id, category, now)
    bot.db.close_user_sessions(guild_id, user.id, now)
    bot.db.open_session(guild_id, user.id, interaction.channel_id, category, now, source="button")
    if new_start:
        bot.notify_followers(interaction.guild, user, category)
    note = ""
    if current is not None:
        note = f"\n（剛才在 {zone_label(current['category'])} 待了 {fmt_duration(now - current['join_ts'])}）"
    session = bot.db.get_open_session(guild_id, user.id)
    await interaction.response.send_message(timer_text(session, now, note), view=TimerView(), ephemeral=True)
    await stop_panel_timer(guild_id, user.id)
    start_panel_timer(interaction, note)
    await bot.refresh_panel(guild_id)


async def panel_leave(interaction: discord.Interaction):
    guild_id, user = interaction.guild_id, interaction.user
    now = int(time.time())
    current = bot.db.get_open_session(guild_id, user.id)
    if current is None or current["source"] != "button":
        hint = "，離開語音頻道就會結束計時" if current is not None else ""
        await interaction.response.send_message(f"你目前沒有用面板打卡{hint}。", ephemeral=True)
        return
    bot.db.close_user_sessions(guild_id, user.id, now, source="button")
    await interaction.response.send_message(
        f"🚪 已離開 **{zone_label(current['category'])}**，這次待了 **{fmt_duration(now - current['join_ts'])}**",
        ephemeral=True,
    )
    await stop_panel_timer(guild_id, user.id)
    await bot.refresh_panel(guild_id)


def nudge_status(guild_id: int, user_id: int, now: int) -> Tuple[str, Optional[int]]:
    """依對方目前的狀態回傳 (預設文字, 這個狀態持續的秒數)；秒數未知時為 None。"""
    current = bot.db.get_open_session(guild_id, user_id)
    if current is not None:
        category = current["category"]
        name = CATEGORIES.get(category, ("", category))[1]
        text = NUDGE_CATEGORY_TEXTS.get(category, f"你已經{name} {NUDGE_TIME_PLACEHOLDER} 了！還不讀書嗎")
        return text, now - current["join_ts"]
    # 正在計時的人本來就列在面板上，但上次離開的時間只有查詢紀錄才看得到，私人模式下不公開
    if bot.db.get_privacy(guild_id) == "public":
        left = bot.db.get_last_leave_ts(guild_id, user_id)
        if left is not None:
            return NUDGE_LEFT_TEXT, max(now - left, 0)
    return NUDGE_NO_TIME_TEXT, None


def nudge_blocked_reason(guild_id: int, target: Union[discord.Member, discord.User], now: int) -> Optional[str]:
    """現在不能催這個人的原因；可以催時回傳 None。"""
    if target.bot:
        return f"**{target.display_name}** 是機器人，不用讀書。"
    wait = bot.nudged_at.get((guild_id, target.id), 0) + NUDGE_COOLDOWN_SECONDS - now
    if wait > 0:
        return f"**{target.display_name}** 剛剛才被催過，{fmt_duration(wait)} 後才能再催一次。"
    return None


async def send_nudge(
    interaction: discord.Interaction, target: Union[discord.Member, discord.User], custom_text: Optional[str] = None
) -> None:
    """@ 指定的成員，並把選單改成結果。custom_text 是自訂文字，None 表示用預設文字。
    訊息發到 /nudge set 指定的頻道；沒有指定就發在按按鈕的頻道，並在一段時間後自動刪除。"""
    guild_id = interaction.guild_id
    now = int(time.time())
    # 選文字的期間對方可能已經被別人催過，送出前再檢查一次
    reason = nudge_blocked_reason(guild_id, target, now)
    if reason:
        await interaction.response.edit_message(content=reason, view=None)
        return

    channel_id = bot.db.get_nudge_channel(guild_id)
    if channel_id is None:
        channel, delete_after, where = interaction.channel, NUDGE_DELETE_AFTER_SECONDS, ""
    else:
        channel = bot.get_channel(channel_id)
        if channel is None:
            log.warning("找不到催讀書頻道 %s（伺服器 %s）", channel_id, guild_id)
            await interaction.response.edit_message(content="找不到催讀書頻道，請管理員用 `/nudge set` 重新設定。", view=None)
            return
        delete_after, where = None, f"（在 {channel.mention}）"

    default_text, seconds = nudge_status(guild_id, target.id, now)
    elapsed = NUDGE_UNKNOWN_TIME if seconds is None else fmt_duration(seconds)
    text = (custom_text or default_text).replace(NUDGE_TIME_PLACEHOLDER, elapsed)
    content = f"{target.mention} {text}"
    if custom_text:
        content += f"\n— {interaction.user.mention}"  # 自訂文字標註是誰寫的；不會 @ 到對方以外的人

    key = (guild_id, target.id)
    bot.nudged_at[key] = now  # 送出前先記下，同時有人按的話只會發一則
    try:
        await channel.send(
            content,
            allowed_mentions=discord.AllowedMentions(everyone=False, roles=False, users=[target]),
            delete_after=delete_after,
        )
    except discord.HTTPException:
        bot.nudged_at.pop(key, None)
        log.exception("無法在頻道 %s 發送催讀書訊息", channel.id)
        await interaction.response.edit_message(content="訊息發送失敗，請檢查機器人在催讀書頻道的權限。", view=None)
        return
    log.info("%s 催 %s 讀書（伺服器 %s）：%s", interaction.user, target, guild_id, text)
    await interaction.response.edit_message(content=f"📣 已提醒 **{target.display_name}**{where}。", view=None)


class NudgeTextModal(discord.ui.Modal, title="自訂催讀書文字"):
    text = discord.ui.TextInput(
        label=f"訊息內容（{NUDGE_TIME_PLACEHOLDER} 會換成對方的時間）",
        style=discord.TextStyle.paragraph,
        max_length=NUDGE_MAX_LENGTH,
    )

    def __init__(self, target: Union[discord.Member, discord.User], parent: "NudgeTextView", default_text: str):
        super().__init__(timeout=300)
        self.target, self.parent = target, parent
        self.text.default = default_text

    async def on_submit(self, interaction: discord.Interaction):
        self.parent.stop()
        await send_nudge(interaction, self.target, self.text.value.strip() or None)


class NudgeTextView(discord.ui.View):
    """選好成員後，選擇要用預設文字還是自訂文字。"""

    def __init__(self, target: Union[discord.Member, discord.User]):
        super().__init__(timeout=300)
        self.target = target
        self.interaction: Optional[discord.Interaction] = None  # 顯示這些按鈕的那次互動，逾時時用來編輯訊息

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(content="⌛ 已逾時，請重新按「催讀書」。", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.button(label="發送預設文字", emoji="📣", style=discord.ButtonStyle.primary)
    async def use_default(self, interaction: discord.Interaction, button: discord.ui.Button):
        self.stop()
        await send_nudge(interaction, self.target)

    @discord.ui.button(label="自訂文字", emoji="✏️", style=discord.ButtonStyle.secondary)
    async def use_custom(self, interaction: discord.Interaction, button: discord.ui.Button):
        # 輸入框可能被按掉，所以這裡不結束 view，還可以改按預設文字
        default_text, _ = nudge_status(interaction.guild_id, self.target.id, int(time.time()))
        await interaction.response.send_modal(NudgeTextModal(self.target, self, default_text))


class NudgeView(discord.ui.View):
    """按下面板的「催讀書」後只有本人看得到的成員選單。"""

    def __init__(self):
        super().__init__(timeout=60)
        self.interaction: Optional[discord.Interaction] = None  # 送出選單的那次互動，逾時時用來編輯訊息

    async def on_timeout(self):
        if self.interaction:
            try:
                await self.interaction.edit_original_response(content="⌛ 已逾時，請重新按「催讀書」。", view=None)
            except discord.HTTPException:
                pass

    @discord.ui.select(cls=discord.ui.UserSelect, placeholder="選擇要提醒的成員")
    async def pick(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        self.stop()
        target = select.values[0]
        now = int(time.time())
        reason = nudge_blocked_reason(interaction.guild_id, target, now)
        if reason:
            await interaction.response.edit_message(content=reason, view=None)
            return
        view = NudgeTextView(target)
        view.interaction = interaction
        default_text, seconds = nudge_status(interaction.guild_id, target.id, now)
        elapsed = NUDGE_UNKNOWN_TIME if seconds is None else fmt_duration(seconds)
        preview = default_text.replace(NUDGE_TIME_PLACEHOLDER, elapsed)
        await interaction.response.edit_message(
            content=f"要用什麼文字提醒 **{target.display_name}**？\n預設文字：{preview}", view=view
        )


async def panel_nudge(interaction: discord.Interaction):
    view = NudgeView()
    view.interaction = interaction
    await interaction.response.send_message("要提醒誰讀書？", view=view, ephemeral=True)


# ================= 使用說明 =================

# 使用說明的內容：(標題, 內文)。新增指令時要一起更新，測試會檢查有沒有漏掉
HELP_SECTIONS = [
    (
        "⏱️ 打卡",
        "進入追蹤中的語音頻道就會自動計時，離開就結束；不想進語音頻道的話，按打卡面板上的按鈕也可以。\n"
        "`/status`　目前在哪裡計時、待了多久\n"
        "`/channels`　有哪些語音頻道會計時",
    ),
    (
        "📊 查統計",
        "`/today`　今天各類別待多久\n"
        "`/stats`　最近幾天的明細與日均\n"
        "`/timeline`　每天幾點開始讀書的時間格\n"
        "`/heatmap`　最近半年的熱力圖\n"
        "`/log`　某天每次進出的時間\n"
        "`/channeltime`　某天在各頻道待多久\n"
        "`/leaderboard`　伺服器排行榜\n"
        "`/export`　匯出 CSV\n"
        "合計只算讀書和工作，休息、吃飯、Minecraft 只單獨列出。",
    ),
    (
        "🔔 開始讀書通知",
        "`/follow on`、`/follow off`　有人開始讀書或工作時私訊通知你（預設關閉，開啟後追蹤所有人）\n"
        "`/follow add`、`/follow remove`　把某人加入或移出追蹤名單\n"
        "`/follow all`、`/follow clear`　名單重設為所有人，或清空\n"
        "`/follow list`　查看目前的設定\n"
        "`/follow hide`、`/follow show`　不讓自己被別人追蹤，或恢復",
    ),
]
HELP_ADMIN_SECTION = (
    "🛠️ 管理員",
    "`/setup`、`/unset`　設定或取消要計時的語音頻道\n"
    "`/panel`　在目前的頻道發佈打卡面板\n"
    "`/add`、`/delete`　補登或刪除某人的時間\n"
    "`/privacy`　成員能不能查詢別人的時間\n"
    "`/report set`、`/report off`　每日排行榜公告\n"
    "`/report preview`、`/report post`　預覽或手動發佈某天的排行榜\n"
    "`/nudge set`、`/nudge off`　「催讀書」訊息要發在哪個頻道",
)


async def send_help(interaction: discord.Interaction) -> None:
    """/help 與面板的「使用說明」共用。管理員指令只顯示給有「管理伺服器」權限的人。"""
    embed = discord.Embed(title="❓ 使用說明", color=0x5865F2)
    sections = HELP_SECTIONS + ([HELP_ADMIN_SECTION] if interaction.user.guild_permissions.manage_guild else [])
    for name, value in sections:
        embed.add_field(name=name, value=value, inline=False)
    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="help", description="查看使用說明（只有自己看得到）")
@app_commands.guild_only()
async def help_cmd(interaction: discord.Interaction):
    await send_help(interaction)


class PanelView(discord.ui.View):
    """打卡面板的按鈕。custom_id 固定，所以機器人重啟後舊面板上的按鈕仍然有效。"""

    def __init__(self):
        super().__init__(timeout=None)
        for cat, name in PANEL_ZONES.items():
            button = discord.ui.Button(
                label=name, emoji=CATEGORIES[cat][0], style=discord.ButtonStyle.primary, custom_id=f"panel:{cat}"
            )
            button.callback = lambda interaction, cat=cat: panel_enter(interaction, cat)
            self.add_item(button)
        leave = discord.ui.Button(label="離開", emoji="🚪", style=discord.ButtonStyle.secondary, custom_id="panel:leave")
        leave.callback = panel_leave
        self.add_item(leave)
        nudge = discord.ui.Button(label="催讀書", emoji="📣", style=discord.ButtonStyle.secondary, custom_id="panel:nudge")
        nudge.callback = panel_nudge
        self.add_item(nudge)
        help_button = discord.ui.Button(
            label="使用說明", emoji="❓", style=discord.ButtonStyle.secondary, custom_id="panel:help"
        )
        help_button.callback = send_help
        self.add_item(help_button)


@bot.tree.command(name="panel", description="在這個頻道發佈打卡面板，按按鈕就能開始工作/讀書/休息/吃飯計時")
@app_commands.default_permissions(manage_guild=True)
@app_commands.guild_only()
async def panel_cmd(interaction: discord.Interaction):
    perms = interaction.app_permissions
    if not (perms.view_channel and perms.send_messages and perms.embed_links):
        await interaction.response.send_message(
            "機器人在這個頻道沒有「檢視頻道」「發送訊息」「嵌入連結」權限，請先調整頻道權限。", ephemeral=True
        )
        return
    message = await interaction.channel.send(embed=build_panel_embed(bot.db, interaction.guild_id), view=PanelView())

    # 每個伺服器只保留一個面板：刪掉舊的，避免名單不同步
    old = bot.db.get_panel(interaction.guild_id)
    bot.db.set_panel(interaction.guild_id, message.channel.id, message.id)
    note = ""
    if old is not None:
        try:
            await bot.get_partial_messageable(old["channel_id"]).get_partial_message(old["message_id"]).delete()
            note = "，舊的面板已刪除"
        except discord.NotFound:
            pass
        except discord.HTTPException:
            note = f"。舊的面板（<#{old['channel_id']}>）無法自動刪除，請手動刪掉"
    await interaction.response.send_message(f"✅ 已發佈打卡面板{note}", ephemeral=True)


# ================= 開始讀書通知 =================

follow_group = app_commands.Group(
    name="follow", description="有人開始讀書或工作時，用私訊通知你", guild_only=True
)


def follow_summary(guild_id: int, user_id: int) -> str:
    enabled, base, exceptions = bot.db.get_follow(guild_id, user_id)
    mentions = "、".join(f"<@{uid}>" for uid in exceptions[:50])
    if len(exceptions) > 50:
        mentions += f"…等 {len(exceptions)} 人"
    if base == "all":
        who = "所有人" + (f"，除了 {mentions}" if exceptions else "")
    else:
        who = mentions or "（沒有任何人，用 `/follow add` 加入）"
    state = "🔔 通知已開啟" if enabled else "🔕 通知未開啟，用 `/follow on` 開啟"
    text = f"{state}\n追蹤名單：{who}"
    if bot.db.is_follow_hidden(guild_id, user_id):
        text += "\n🙈 你設定了不被追蹤，用 `/follow show` 取消"
    return text


async def reply_follow(interaction: discord.Interaction, message: str = "") -> None:
    summary = follow_summary(interaction.guild_id, interaction.user.id)
    await interaction.response.send_message(f"{message}\n{summary}".strip(), ephemeral=True)


@follow_group.command(name="on", description="開啟通知（預設追蹤伺服器裡的所有人）")
async def follow_on_cmd(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)
    # 先試發一則，確定對方收得到私訊
    try:
        await interaction.user.send(
            f"🔔 已開啟「{discord.utils.escape_markdown(interaction.guild.name)}」的開始讀書通知。"
            "想關閉的話，請在伺服器裡用 `/follow off`。"
        )
    except discord.Forbidden:
        await interaction.followup.send(
            "我沒辦法私訊你，所以沒有開啟通知。請在這個伺服器的「隱私設定」允許私人訊息後再試一次。", ephemeral=True
        )
        return
    bot.db.set_follow_enabled(interaction.guild_id, interaction.user.id, True)
    await interaction.followup.send(follow_summary(interaction.guild_id, interaction.user.id), ephemeral=True)


@follow_group.command(name="off", description="關閉通知（追蹤名單會保留）")
async def follow_off_cmd(interaction: discord.Interaction):
    bot.db.set_follow_enabled(interaction.guild_id, interaction.user.id, False)
    await interaction.response.send_message("🔕 已關閉通知，追蹤名單會保留。", ephemeral=True)


async def change_follow(interaction: discord.Interaction, member: discord.Member, following: bool) -> None:
    if member.bot or member.id == interaction.user.id:
        await interaction.response.send_message("不能選擇自己或機器人。", ephemeral=True)
        return
    changed = bot.db.set_following(interaction.guild_id, interaction.user.id, member.id, following)
    if changed:
        message = f"✅ 已{'追蹤' if following else '取消追蹤'} {member.mention}"
    else:
        message = f"{member.mention} 本來就{'在' if following else '不在'}追蹤名單裡"
    if following and bot.db.is_follow_hidden(interaction.guild_id, member.id):
        message += "\n⚠️ 對方設定了不被追蹤，所以你不會收到對方的通知，除非對方取消設定"
    await reply_follow(interaction, message)


@follow_group.command(name="add", description="把某人加入你的追蹤名單")
@app_commands.describe(member="要追蹤的成員")
async def follow_add_cmd(interaction: discord.Interaction, member: discord.Member):
    await change_follow(interaction, member, True)


@follow_group.command(name="remove", description="把某人移出你的追蹤名單")
@app_commands.describe(member="不想再收到通知的成員")
async def follow_remove_cmd(interaction: discord.Interaction, member: discord.Member):
    await change_follow(interaction, member, False)


@follow_group.command(name="all", description="把追蹤名單重設為伺服器裡的所有人")
async def follow_all_cmd(interaction: discord.Interaction):
    bot.db.reset_follow_list(interaction.guild_id, interaction.user.id, "all")
    await reply_follow(interaction, "✅ 已重設追蹤名單")


@follow_group.command(name="clear", description="清空追蹤名單，之後只追蹤你用 /follow add 加入的人")
async def follow_clear_cmd(interaction: discord.Interaction):
    bot.db.reset_follow_list(interaction.guild_id, interaction.user.id, "none")
    await reply_follow(interaction, "✅ 已清空追蹤名單")


@follow_group.command(name="hide", description="不被追蹤：你開始讀書或工作時，不會通知任何人")
async def follow_hide_cmd(interaction: discord.Interaction):
    bot.db.set_follow_hidden(interaction.guild_id, interaction.user.id, True)
    await interaction.response.send_message(
        "🙈 已設定不被追蹤，你開始讀書或工作時不會通知任何人。打卡面板和統計不受影響。\n想恢復的話用 `/follow show`。",
        ephemeral=True,
    )


@follow_group.command(name="show", description="取消不被追蹤：你開始讀書或工作時，會通知追蹤你的人")
async def follow_show_cmd(interaction: discord.Interaction):
    bot.db.set_follow_hidden(interaction.guild_id, interaction.user.id, False)
    await interaction.response.send_message("👀 你現在可以被追蹤，開始讀書或工作時會通知追蹤你的人。", ephemeral=True)


@follow_group.command(name="list", description="查看通知有沒有開啟，以及你的追蹤名單")
async def follow_list_cmd(interaction: discord.Interaction):
    await reply_follow(interaction)


bot.tree.add_command(follow_group)


# ================= 統計指令 =================

async def ensure_can_view(interaction: discord.Interaction, target: discord.abc.User) -> bool:
    """依伺服器的查詢權限設定，檢查能不能查詢 target 的紀錄；不行時回覆錯誤訊息。"""
    if (
        target.id == interaction.user.id
        or bot.db.get_privacy(interaction.guild_id) == "public"
        or interaction.user.guild_permissions.manage_guild
    ):
        return True
    await interaction.response.send_message("🔒 這個伺服器設定為只能查詢自己的紀錄（管理員除外）", ephemeral=True)
    return False


@bot.tree.command(name="today", description="查看今天在各類頻道待了多久")
@app_commands.describe(member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def today_cmd(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    now = int(time.time())
    today = datetime.now(TZ).date()
    start = day_start_ts(today, TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, now)
    totals = aggregate(sessions, start, now, now, TZ).get(today, {})

    embed = discord.Embed(title=f"📅 {fmt_date(today)} 今日統計", color=0x57F287)
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    for cat in CATEGORIES:
        embed.add_field(name=cat_label(cat), value=fmt_duration(totals.get(cat, 0)), inline=True)
    embed.add_field(name=TOTAL_LABEL, value=fmt_duration(counted_total(totals)), inline=False)

    current = bot.db.get_open_session(interaction.guild_id, target.id)
    if current:
        embed.set_footer(text=f"目前在 {cat_label(current['category'])}，已待 {fmt_duration(now - current['join_ts'])}")
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="stats", description="查看最近 N 天每天的統計")
@app_commands.describe(days="天數（1~186，預設 7；超過 31 天改為每週一行）", member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def stats_cmd(interaction: discord.Interaction, days: app_commands.Range[int, 1, 186] = 7, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    now = int(time.time())
    today = datetime.now(TZ).date()
    first_day = today - timedelta(days=days - 1)
    start = day_start_ts(first_day, TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, now)
    by_day = aggregate(sessions, start, now, now, TZ)

    # 天數太多時一天一行會超過 embed 字數上限，改成以週（週一～週日）為單位
    weekly = days > 31
    rows = {}  # 標籤 -> {類別: 秒數}
    grand = {cat: 0 for cat in CATEGORIES}
    for i in range(days):
        d = first_day + timedelta(days=i)
        if weekly:
            week_start = max(d - timedelta(days=d.weekday()), first_day)
            week_end = min(week_start + timedelta(days=6 - week_start.weekday()), today)
            label = f"{week_start:%m/%d}~{week_end:%m/%d}"
        else:
            label = fmt_date(d)
        row = rows.setdefault(label, {cat: 0 for cat in CATEGORIES})
        for cat, sec in by_day.get(d, {}).items():
            if cat in row:
                row[cat] += sec
                grand[cat] += sec

    lines = []
    for label, row in rows.items():
        parts = [f"{CATEGORIES[cat][0]} {fmt_duration(sec)}" for cat, sec in row.items() if sec]
        lines.append(f"`{label}` " + ("　".join(parts) if parts else "—"))

    embed = discord.Embed(title=f"📊 最近 {days} 天統計", description="\n".join(lines), color=0xFEE75C)
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    for cat in CATEGORIES:
        embed.add_field(
            name=cat_label(cat),
            value=f"{fmt_duration(grand[cat])}\n日均 {fmt_duration(grand[cat] // days)}",
            inline=True,
        )
    embed.add_field(name=TOTAL_LABEL, value=fmt_duration(counted_total(grand)), inline=False)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="timeline", description="用時間格查看每天幾點開始讀書、工作到幾點")
@app_commands.describe(days="天數（1~31，預設 14）", member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def timeline_cmd(interaction: discord.Interaction, days: app_commands.Range[int, 1, 31] = 14, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    now = int(time.time())
    first_day = local_now().date() - timedelta(days=days - 1)
    start = day_start_ts(first_day, TZ)
    sessions = [
        s for s in bot.db.query_sessions(interaction.guild_id, target.id, start, now) if s["category"] in REPORT_CATEGORIES
    ]
    by_day = clock_segments(sessions, start, now, now, TZ)
    totals = aggregate(sessions, start, now, now, TZ)
    rows = []
    for i in range(days):
        day = first_day + timedelta(days=i)
        segments = by_day.get(day, [])
        rows.append(DayRow(
            day,
            [(cat, begin, end) for cat, begin, end, _ in segments],
            # 從前一天延續過午夜的時段不算當天的「開始」
            min((begin for _, begin, _, continued in segments if not continued), default=None),
            counted_total(totals.get(day, {})),
        ))
    embed = discord.Embed(
        title=f"🗓️ 最近 {days} 天的讀書時間格",
        description="一列是一天，一格是半小時。🟦 讀書　🟧 工作\nStart 是當天第一次開始的時間，Total 是讀書＋工作的合計。",
        color=0x338CED,
    )
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    embed.set_image(url="attachment://timeline.png")
    embed.set_footer(text=f"時區 {TZ.key}")
    await interaction.response.send_message(embed=embed, file=discord.File(render_timeline(rows), filename="timeline.png"))


@bot.tree.command(name="heatmap", description="用熱力圖查看最近半年每天讀書＋工作多久")
@app_commands.describe(member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def heatmap_cmd(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    now = int(time.time())
    today = local_now().date()
    first_day = today - timedelta(days=today.weekday(), weeks=HEATMAP_WEEKS - 1)
    start = day_start_ts(first_day, TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, now)
    totals = {d: counted_total(t) for d, t in aggregate(sessions, start, now, now, TZ).items()}
    totals = {d: sec for d, sec in totals.items() if sec}

    embed = discord.Embed(
        title="🔥 最近半年的讀書熱力圖", description="一格是一天，顏色越亮表示讀書＋工作越久。", color=0x338CED
    )
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    embed.add_field(name=TOTAL_LABEL, value=fmt_duration(sum(totals.values())), inline=True)
    embed.add_field(name="有紀錄的天數", value=f"{len(totals)} 天", inline=True)
    if totals:
        best = max(totals, key=totals.get)
        embed.add_field(name="最久的一天", value=f"{fmt_date(best)}　{fmt_duration(totals[best])}", inline=True)
    embed.set_image(url="attachment://heatmap.png")
    embed.set_footer(text=f"{first_day:%Y/%m/%d} ~ {today:%Y/%m/%d}・時區 {TZ.key}")
    image = render_heatmap(totals, first_day, today)
    await interaction.response.send_message(embed=embed, file=discord.File(image, filename="heatmap.png"))


@bot.tree.command(name="log", description="查看某天的進出時間紀錄")
@app_commands.describe(date="日期，格式 YYYY-MM-DD（預設今天）", member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def log_cmd(interaction: discord.Interaction, date: Optional[str] = None, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date() if date else datetime.now(TZ).date()
    except ValueError:
        await interaction.response.send_message("日期格式錯誤，請使用 `YYYY-MM-DD`，例如 `2026-09-29`", ephemeral=True)
        return

    now = int(time.time())
    start = day_start_ts(day, TZ)
    end = day_start_ts(day + timedelta(days=1), TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, end)

    lines = []
    for s in sessions:
        leave = s["leave_ts"]
        # 跨日的時段在前後加上日期標示
        join_txt = fmt_clock(s["join_ts"]) if s["join_ts"] >= start else f"(前一天) {fmt_clock(s['join_ts'])}"
        if leave is None:
            leave_txt = "進行中"
        elif leave > end:
            leave_txt = f"(隔天) {fmt_clock(leave)}"
        else:
            leave_txt = fmt_clock(leave)
        duration = fmt_duration((leave if leave is not None else now) - s["join_ts"])
        emoji = CATEGORIES.get(s["category"], ("❔",))[0]
        where = where_label(s["source"], s["category"], s["channel_id"])
        lines.append(f"{emoji} {where}　`{join_txt} → {leave_txt}`　({duration})")

    description = "\n".join(lines) if lines else "這天沒有任何紀錄"
    if len(description) > 4000:
        description = description[:4000] + "\n…（紀錄過多，已截斷，可用 /export 匯出完整資料）"
    embed = discord.Embed(title=f"🕒 {fmt_date(day)} 進出紀錄", description=description, color=0xEB459E)
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="channeltime", description="查看某天在每個語音頻道各待了多久")
@app_commands.describe(date="日期，格式 YYYY-MM-DD（預設今天）", member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def channeltime_cmd(interaction: discord.Interaction, date: Optional[str] = None, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    try:
        day = datetime.strptime(date, "%Y-%m-%d").date() if date else datetime.now(TZ).date()
    except ValueError:
        await interaction.response.send_message("日期格式錯誤，請使用 `YYYY-MM-DD`，例如 `2026-09-29`", ephemeral=True)
        return

    now = int(time.time())
    start = day_start_ts(day, TZ)
    end = min(day_start_ts(day + timedelta(days=1), TZ), now)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, end)
    by_channel = aggregate_by_channel(sessions, start, end, now)

    rows = sorted(
        ((cid, cat, sec) for cid, totals in by_channel.items() for cat, sec in totals.items()),
        key=lambda x: x[2],
        reverse=True,
    )
    lines = [
        f"{CATEGORIES.get(cat, ('❔',))[0]} {'手動補登' if cid == MANUAL_CHANNEL_ID else f'<#{cid}>'}　**{fmt_duration(sec)}**"
        for cid, cat, sec in rows
    ]
    if lines:
        counted = sum(sec for _, cat, sec in rows if cat in REPORT_CATEGORIES)
        lines.append(f"\n{TOTAL_LABEL} **{fmt_duration(counted)}**")
    embed = discord.Embed(
        title=f"🎧 {fmt_date(day)} 各頻道時間",
        description="\n".join(lines) if lines else "這天沒有任何紀錄",
        color=0x3BA55D,
    )
    embed.set_author(name=target.display_name, icon_url=target.display_avatar.url)
    await interaction.response.send_message(embed=embed)


@bot.tree.command(name="status", description="查看目前在哪裡計時、待了多久")
@app_commands.describe(member="要查詢的成員（預設為自己）")
@app_commands.guild_only()
async def status_cmd(interaction: discord.Interaction, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    current = bot.db.get_open_session(interaction.guild_id, target.id)
    if current is None:
        await interaction.response.send_message(f"**{target.display_name}** 目前不在追蹤中的語音頻道，也沒有用面板打卡")
        return
    elapsed = int(time.time()) - current["join_ts"]
    if current["source"] == "button":
        where = f"**{zone_label(current['category'])}**（打卡面板）"
    else:
        where = f"<#{current['channel_id']}>（{cat_label(current['category'])}）"
    await interaction.response.send_message(
        f"**{target.display_name}** 從 `{fmt_clock(current['join_ts'])}` 起在 {where}，已待 **{fmt_duration(elapsed)}**"
    )


@bot.tree.command(name="leaderboard", description="伺服器排行榜")
@app_commands.describe(category="依哪個類別排名（預設讀書）", days="統計最近幾天（1~365，預設 7）")
@app_commands.choices(category=CATEGORY_CHOICES)
@app_commands.guild_only()
async def leaderboard_cmd(
    interaction: discord.Interaction,
    category: Optional[app_commands.Choice[str]] = None,
    days: app_commands.Range[int, 1, 365] = 7,
):
    cat = category.value if category else "study"
    now = int(time.time())
    start = day_start_ts(datetime.now(TZ).date() - timedelta(days=days - 1), TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, None, start, now)
    by_user = aggregate_by_user(sessions, start, now, now)

    ranking = sorted(
        ((uid, totals.get(cat, 0)) for uid, totals in by_user.items() if totals.get(cat, 0) > 0),
        key=lambda x: x[1],
        reverse=True,
    )[:10]
    medals = ["🥇", "🥈", "🥉"]
    lines = [
        f"{medals[i] if i < 3 else f'`#{i + 1}`'} <@{uid}>　**{fmt_duration(sec)}**"
        for i, (uid, sec) in enumerate(ranking)
    ]
    embed = discord.Embed(
        title=f"🏆 {cat_label(cat)} 排行榜（最近 {days} 天）",
        description="\n".join(lines) if lines else "還沒有任何紀錄",
        color=0xF1C40F,
    )
    await interaction.response.send_message(embed=embed, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="export", description="匯出最近 N 天的原始進出紀錄（CSV）")
@app_commands.describe(days="天數（1~365，預設 30）", member="要匯出的成員（預設為自己）")
@app_commands.guild_only()
async def export_cmd(interaction: discord.Interaction, days: app_commands.Range[int, 1, 365] = 30, member: Optional[discord.Member] = None):
    target = member or interaction.user
    if not await ensure_can_view(interaction, target):
        return
    now = int(time.time())
    start = day_start_ts(datetime.now(TZ).date() - timedelta(days=days - 1), TZ)
    sessions = bot.db.query_sessions(interaction.guild_id, target.id, start, now)

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["category", "channel_id", "join_time", "leave_time", "duration_minutes", "source"])
    for s in sessions:
        leave = s["leave_ts"]
        writer.writerow([
            s["category"],
            s["channel_id"],
            datetime.fromtimestamp(s["join_ts"], TZ).isoformat(timespec="seconds"),
            datetime.fromtimestamp(leave, TZ).isoformat(timespec="seconds") if leave is not None else "",
            round(((leave if leave is not None else now) - s["join_ts"]) / 60, 1),
            s["source"],
        ])
    data = io.BytesIO(buf.getvalue().encode("utf-8-sig"))  # 加 BOM 讓 Excel 正確顯示中文
    filename = f"timerecord_{target.id}_{datetime.now(TZ):%Y%m%d}.csv"
    await interaction.response.send_message(
        f"📁 {target.display_name} 最近 {days} 天的紀錄（共 {len(sessions)} 筆）",
        file=discord.File(data, filename=filename),
        ephemeral=True,
    )


async def login_with_retry(token: str) -> None:
    """登入；被限速時在程式內等待後重試，而不是直接結束讓平台每幾秒重啟一次、反覆撞上封鎖。"""
    delay = LOGIN_RETRY_SECONDS
    while True:
        try:
            await bot.login(token)
            return
        except discord.HTTPException as e:
            if e.status != 429:
                raise
            try:
                retry_after = float(e.response.headers.get("Retry-After", 0))
            except (TypeError, ValueError):
                retry_after = 0
            wait = max(delay, retry_after)
            log.warning("登入被 Discord 限速（%s），%d 秒後重試", e.text, wait)
            # 不要關掉 bot.http：重新 login 時新的 session 會沿用同一個已關閉的 connector，變成 "Session is closed"
            await asyncio.sleep(wait)
            delay = min(delay * 2, LOGIN_RETRY_MAX_SECONDS)


async def main() -> None:
    async with bot:
        await login_with_retry(TOKEN)
        await bot.connect()


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("請在 .env 設定 DISCORD_TOKEN")
    discord.utils.setup_logging(level=logging.INFO)
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
