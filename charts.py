"""把統計資料畫成 PNG 圖片（/timeline 與 /heatmap）。

圖片裡只用數字和英文：主機上不一定有中文字型，Pillow 內建的字型也不含中文。
"""
import io
from datetime import date, timedelta
from typing import Dict, List, NamedTuple, Optional, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

SURFACE = "#191919"
EMPTY = "#303030"
INK = "#efefef"
INK_MUTED = "#9c9c9c"
# 類別代碼 -> (顏色, 圖例文字)
SERIES = {"study": ("#338ced", "Study"), "work": ("#e76624", "Work")}
# 熱力圖的顏色：(至少幾秒, 顏色, 圖例文字)，由少到多
LEVELS = [
    (1, "#1757ac", "<1h"),
    (3600, "#2370cd", "1h+"),
    (2 * 3600, "#519ced", "2h+"),
    (4 * 3600, "#9dc8f7", "4h+"),
    (6 * 3600, "#cce3fd", "6h+"),
]
WEEKDAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
DAY_SECONDS = 24 * 3600


class DayRow(NamedTuple):
    """時間格的一列。segments 是 (類別, 開始, 結束)，以當地時間午夜後的秒數表示。"""
    day: date
    segments: Sequence[Tuple[str, int, int]]
    first_start: Optional[int]  # 當天第一次開始的時間（午夜後秒數）；沒有則為 None
    total: int


def _font(size: int):
    return ImageFont.load_default(size)


def _png(image: Image.Image) -> io.BytesIO:
    buf = io.BytesIO()
    image.save(buf, "PNG")
    buf.seek(0)
    return buf


def _hours(seconds: int) -> str:
    return f"{seconds // 3600}h{seconds % 3600 // 60:02d}m"


def render_timeline(rows: List[DayRow]) -> io.BytesIO:
    """一列一天、一格半小時；格子依實際時間填色，所以 08:12 開始的話，該格會從中間開始有顏色。"""
    cell, gap, row_h, left, top, right = 20, 2, 26, 110, 70, 190
    grid_w = 48 * cell
    img = Image.new("RGB", (left + grid_w + right, top + len(rows) * row_h + 16), SURFACE)
    draw = ImageDraw.Draw(img)
    font = _font(16)

    x = left
    for color, label in SERIES.values():
        draw.rounded_rectangle((x, 12, x + 14, 26), 3, fill=color)
        draw.text((x + 22, 19), label, font=font, fill=INK_MUTED, anchor="lm")
        x += 90
    for hour in range(0, 25, 3):
        draw.text((left + hour * 2 * cell, top - 14), f"{hour:02d}", font=font, fill=INK_MUTED, anchor="mm")
    start_x, total_x = left + grid_w + 85, left + grid_w + right - 16
    draw.text((start_x, top - 14), "Start", font=font, fill=INK_MUTED, anchor="rm")
    draw.text((total_x, top - 14), "Total", font=font, fill=INK_MUTED, anchor="rm")

    for i, row in enumerate(rows):
        y0 = top + i * row_h
        y1, mid = y0 + row_h - gap - 1, y0 + (row_h - gap) // 2
        draw.text((left - 18, mid), f"{row.day:%m/%d} {WEEKDAYS[row.day.weekday()]}", font=font, fill=INK_MUTED, anchor="rm")
        draw.rectangle((left, y0, left + grid_w - 1, y1), fill=EMPTY)
        for category, begin, end in row.segments:
            a = left + begin * grid_w // DAY_SECONDS
            b = left + end * grid_w // DAY_SECONDS
            # 很短的時段也至少畫 3px，並避免超出右邊界
            a = min(a, left + grid_w - 3)
            draw.rectangle((a, y0, max(b - 1, a + 2), y1), fill=SERIES[category][0])
        # 在上面畫出格線，把整條切成半小時一格；整點的間隔較寬，比較好對時間
        for n in range(1, 48):
            x = left + n * cell
            draw.rectangle((x - 1, y0, x if n % 2 == 0 else x - 1, y1), fill=SURFACE)
        if row.first_start is not None:
            text = f"{row.first_start // 3600:02d}:{row.first_start % 3600 // 60:02d}"
            draw.text((start_x, mid), text, font=font, fill=INK, anchor="rm")
        if row.total:
            draw.text((total_x, mid), _hours(row.total), font=font, fill=INK, anchor="rm")
    return _png(img)


def level_color(seconds: int) -> str:
    color = EMPTY
    for minimum, level, _ in LEVELS:
        if seconds >= minimum:
            color = level
    return color


def render_heatmap(totals: Dict[date, int], first: date, last: date) -> io.BytesIO:
    """一欄一週、一列一個星期幾。first 必須是星期一；last 之後的日子不畫。"""
    cell, step, left, top = 28, 32, 60, 44
    weeks = (last - first).days // 7 + 1
    width = max(left + weeks * step + 16, 620)
    img = Image.new("RGB", (width, top + 7 * step + 52), SURFACE)
    draw = ImageDraw.Draw(img)
    font = _font(16)

    for i in (0, 2, 4, 6):
        draw.text((left - 12, top + i * step + cell // 2), WEEKDAYS[i], font=font, fill=INK_MUTED, anchor="rm")
    labelled = None
    for week in range(weeks):
        monday = first + timedelta(days=week * 7)
        # 月份標在含有該月 1 號的那一欄；第一欄若馬上就換月則不標，避免文字重疊
        month = (monday + timedelta(days=6)).month
        if month != labelled:
            if week > 0 or (monday + timedelta(days=20)).month == month:
                draw.text((left + week * step, top - 16), MONTHS[month - 1], font=font, fill=INK_MUTED, anchor="lm")
            labelled = month
    for n in range((last - first).days + 1):
        x, y = left + n // 7 * step, top + n % 7 * step
        color = level_color(totals.get(first + timedelta(days=n), 0))
        draw.rounded_rectangle((x, y, x + cell - 1, y + cell - 1), 4, fill=color)

    x, y = left, top + 7 * step + 24
    for color, label in [(EMPTY, "0")] + [(color, label) for _, color, label in LEVELS]:
        draw.rounded_rectangle((x, y - 9, x + 17, y + 8), 3, fill=color)
        draw.text((x + 26, y), label, font=font, fill=INK_MUTED, anchor="lm")
        x += 46 + int(draw.textlength(label, font=font))
    return _png(img)
