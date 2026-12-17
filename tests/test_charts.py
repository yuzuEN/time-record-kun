"""時間格（/timeline）與熱力圖（/heatmap）的測試。執行：python -m unittest discover tests"""
import os
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch
from zoneinfo import ZoneInfo

# 必須在 import bot 之前設定，避免測試建立或寫入真正的資料庫檔案
os.environ["DB_PATH"] = ":memory:"
os.environ["TIMEZONE"] = "Asia/Taipei"

from PIL import Image, ImageColor  # noqa: E402

import bot  # noqa: E402
import charts  # noqa: E402
from db import Database  # noqa: E402
from stats import clock_segments, day_start_ts  # noqa: E402

G, ME = 1, 100
TZ = ZoneInfo("Asia/Taipei")
DAY = date(2026, 12, 16)
D0 = day_start_ts(DAY, TZ)
H = 3600


def session(category, join, leave):
    return {"category": category, "join_ts": join, "leave_ts": leave}


class ClockSegmentsTest(unittest.TestCase):
    def test_splits_at_midnight_and_marks_continuation(self):
        rows = [session("study", D0 + 23 * H, D0 + 25 * H)]
        self.assertEqual(clock_segments(rows, D0, D0 + 48 * H, D0 + 48 * H, TZ), {
            DAY: [("study", 23 * H, 24 * H, False)],
            DAY + timedelta(days=1): [("study", 0, H, True)],
        })

    def test_open_session_ends_now_and_range_start_clips(self):
        rows = [session("work", D0 - H, None)]
        self.assertEqual(
            clock_segments(rows, D0, D0 + 24 * H, D0 + 90, TZ), {DAY: [("work", 0, 90, True)]}
        )

    def test_daylight_saving_days_stay_within_the_day(self):
        tz = ZoneInfo("America/New_York")
        for day in (date(2026, 3, 8), date(2026, 11, 1)):
            start, end = day_start_ts(day, tz), day_start_ts(day + timedelta(days=1), tz)
            self.assertEqual(
                clock_segments([session("study", start, end)], start, end, end, tz),
                {day: [("study", 0, 24 * H, False)]},
            )


class RenderTest(unittest.TestCase):
    def test_level_thresholds(self):
        colors = [charts.level_color(s) for s in (0, 1, H - 1, H, 2 * H, 4 * H, 6 * H, 20 * H)]
        ramp = [c for _, c, _ in charts.LEVELS]
        self.assertEqual(colors, [charts.EMPTY, ramp[0], ramp[0], ramp[1], ramp[2], ramp[3], ramp[4], ramp[4]])

    def test_timeline_colours_the_right_hours(self):
        row = charts.DayRow(DAY, [("study", 8 * H, 10 * H), ("work", 86390, 86400)], 8 * H, 2 * H)
        img = Image.open(charts.render_timeline([row])).convert("RGB")
        at = lambda hour: img.getpixel((110 + int(hour * 40), 75))  # 左邊界 110px，一小時 40px
        self.assertEqual(at(8.25), ImageColor.getrgb(charts.SERIES["study"][0]))
        self.assertEqual(at(7.75), ImageColor.getrgb(charts.EMPTY))
        self.assertEqual(at(10.25), ImageColor.getrgb(charts.EMPTY))
        self.assertEqual(img.getpixel((110 + 959, 75)), ImageColor.getrgb(charts.SERIES["work"][0]))
        self.assertEqual(img.getpixel((110 + 960, 75)), ImageColor.getrgb(charts.SURFACE))

    def test_heatmap_omits_future_days(self):
        first = date(2026, 12, 14)  # 星期一
        img = Image.open(charts.render_heatmap({DAY: 7 * H}, first, DAY)).convert("RGB")
        at = lambda weekday: img.getpixel((60 + 14, 44 + weekday * 32 + 14))
        self.assertEqual(at(0), ImageColor.getrgb(charts.EMPTY))
        self.assertEqual(at(2), ImageColor.getrgb(charts.LEVELS[-1][1]))
        self.assertEqual(at(3), ImageColor.getrgb(charts.SURFACE))


class ChartCommandsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.db = Database(":memory:")
        now = D0 + 12 * H
        for target, attr, value in (
            (bot.bot, "db", self.db),
            (bot.time, "time", MagicMock(return_value=now)),
            (bot, "local_now", MagicMock(return_value=datetime.fromtimestamp(now, TZ))),
        ):
            p = patch.object(target, attr, value)
            p.start()
            self.addCleanup(p.stop)
        self.it = MagicMock(guild_id=G)
        self.it.user.id = ME
        self.it.user.display_name = "小明"
        self.it.user.display_avatar.url = "https://example.com/a.png"
        self.it.response.send_message = AsyncMock()

    def add(self, category, join, leave):
        self.db.add_session(G, ME, 0, category, join, leave, source="manual")

    async def test_timeline_rows(self):
        self.add("study", D0 - H, D0 + H)          # 跨午夜
        self.add("rest", D0 + 6 * H, D0 + 7 * H)   # 休息不畫
        self.add("work", D0 + 8 * H, D0 + 9 * H)
        with patch.object(bot, "render_timeline", wraps=bot.render_timeline) as render:
            await bot.timeline_cmd.callback(self.it, days=3, member=None)
        rows = render.call_args.args[0]
        self.assertEqual([r.day for r in rows], [DAY - timedelta(days=2), DAY - timedelta(days=1), DAY])
        self.assertEqual([r.first_start for r in rows], [None, 23 * H, 8 * H])  # 延續過午夜的不算開始
        self.assertEqual([r.total for r in rows], [0, H, 2 * H])
        kwargs = self.it.response.send_message.call_args.kwargs
        self.assertEqual(kwargs["embed"].image.url, "attachment://" + kwargs["file"].filename)

    async def test_heatmap_totals_and_range(self):
        self.add("study", D0, D0 + H)
        self.add("rest", D0 + H, D0 + 5 * H)
        self.add("work", D0 - 24 * H, D0 - 22 * H)
        with patch.object(bot, "render_heatmap", wraps=bot.render_heatmap) as render:
            await bot.heatmap_cmd.callback(self.it, member=None)
        totals, first, last = render.call_args.args
        self.assertEqual(totals, {DAY: H, DAY - timedelta(days=1): 2 * H})
        self.assertEqual((first.weekday(), last), (0, DAY))
        self.assertEqual((last - first).days // 7 + 1, 26)
        fields = {f.name: f.value for f in self.it.response.send_message.call_args.kwargs["embed"].fields}
        self.assertEqual(fields["有紀錄的天數"], "2 天")
        self.assertIn("2h00m00s", fields["最久的一天"])


if __name__ == "__main__":
    unittest.main()
