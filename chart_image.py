"""
Daily candlestick chart with the entry and stop lines, drawn with Pillow only
(no matplotlib), for the breakout email.

render_levels_chart(ticker, daily_df, entry, stop) -> PNG bytes, or None if
the data is missing. Labels are in English/numbers only, so no right-to-left
text shaping is needed.
"""

from __future__ import annotations

import io

import pandas as pd
from PIL import Image, ImageDraw, ImageFont

W, H = 1120, 600                     # drawn at 2x, shown at ~560px wide in the email
PAD_L, PAD_R, PAD_T, PAD_B = 24, 150, 64, 36
VOL_SHARE = 0.18                     # bottom part of the plot used for volume bars

BG = (24, 24, 38)
GRID = (42, 42, 61)
TEXT = (200, 200, 220)
UP = (38, 194, 129)
DOWN = (239, 83, 80)
ENTRY = (61, 214, 140)
STOP = (255, 92, 92)
VOL = (70, 70, 100)


def _font(size: int):
    try:
        return ImageFont.load_default(size=size)
    except TypeError:                # very old Pillow without scalable default font
        return ImageFont.load_default()


def _dashed_hline(draw, x0, x1, y, color, width=3, dash=14, gap=9):
    x = x0
    while x < x1:
        draw.line([(x, y), (min(x + dash, x1), y)], fill=color, width=width)
        x += dash + gap


def _tag(draw, x, y, text, color, font):
    """Price tag at the right edge of the plot, centred on y."""
    box = draw.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    draw.rounded_rectangle([x, y - h / 2 - 8, x + w + 16, y + h / 2 + 8], radius=6, fill=color)
    draw.text((x + 8, y - h / 2 - box[1]), text, fill=(15, 15, 23), font=font)


def render_levels_chart(ticker: str, daily: pd.DataFrame | None, entry, stop, bars: int = 90,
                        stop_pct=None) -> bytes | None:
    try:
        entry, stop = float(entry), float(stop)
    except (TypeError, ValueError):
        return None
    if daily is None or len(daily) < 10 or not {"Open", "High", "Low", "Close"} <= set(daily.columns):
        return None
    df = daily.dropna(subset=["Open", "High", "Low", "Close"]).tail(bars)
    if len(df) < 10:
        return None

    lo = min(df["Low"].min(), stop)
    hi = max(df["High"].max(), entry)
    span = hi - lo or 1.0
    lo, hi = lo - span * 0.05, hi + span * 0.05

    img = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(img)
    f_title, f_tag, f_axis = _font(30), _font(22), _font(18)

    plot_x0, plot_x1 = PAD_L, W - PAD_R
    plot_y0, plot_y1 = PAD_T, H - PAD_B
    price_y1 = plot_y1 - (plot_y1 - plot_y0) * VOL_SHARE

    def y_of(p: float) -> float:
        return price_y1 - (p - lo) / (hi - lo) * (price_y1 - plot_y0)

    # grid with price labels
    for i in range(5):
        p = lo + (hi - lo) * i / 4
        y = y_of(p)
        draw.line([(plot_x0, y), (plot_x1, y)], fill=GRID, width=1)
        draw.text((plot_x1 + 8, y - 10), f"{p:,.2f}", fill=(120, 120, 145), font=f_axis)

    n = len(df)
    step = (plot_x1 - plot_x0) / n
    body = max(2.0, step * 0.62)
    vmax = float(df["Volume"].max()) if "Volume" in df.columns and df["Volume"].max() > 0 else 0.0

    for i, (_, row) in enumerate(df.iterrows()):
        cx = plot_x0 + step * (i + 0.5)
        o, h, l, c = row["Open"], row["High"], row["Low"], row["Close"]
        color = UP if c >= o else DOWN
        draw.line([(cx, y_of(h)), (cx, y_of(l))], fill=color, width=2)
        top, bot = y_of(max(o, c)), y_of(min(o, c))
        draw.rectangle([cx - body / 2, top, cx + body / 2, max(bot, top + 1)], fill=color)
        if vmax:
            vh = float(row["Volume"]) / vmax * (plot_y1 - price_y1 - 6)
            draw.rectangle([cx - body / 2, plot_y1 - vh, cx + body / 2, plot_y1], fill=VOL)

    # entry and stop lines with price tags
    _dashed_hline(draw, plot_x0, plot_x1, y_of(entry), ENTRY)
    draw.line([(plot_x0, y_of(stop)), (plot_x1, y_of(stop))], fill=STOP, width=3)
    _tag(draw, plot_x1 + 4, y_of(entry), f"Entry {entry:,.2f}", ENTRY, f_tag)
    _tag(draw, plot_x1 + 4, y_of(stop), f"Stop {stop:,.2f}", STOP, f_tag)

    # title and date range
    last = df.index[-1]
    last_txt = last.strftime("%d/%m/%Y") if hasattr(last, "strftime") else str(last)
    first = df.index[0]
    first_txt = first.strftime("%d/%m/%Y") if hasattr(first, "strftime") else str(first)
    try:
        risk = float(stop_pct)          # same stop % as the email table
    except (TypeError, ValueError):
        risk = (entry - stop) / entry * 100 if entry else 0
    draw.text((PAD_L, 16), f"{ticker}  ·  close {df['Close'].iloc[-1]:,.2f}  ·  risk {risk:.1f}%",
              fill=(245, 245, 247), font=f_title)
    draw.text((PAD_L, H - 28), f"{first_txt} - {last_txt}  ·  daily", fill=(120, 120, 145), font=f_axis)

    out = io.BytesIO()
    img.save(out, format="PNG", optimize=True)
    return out.getvalue()
