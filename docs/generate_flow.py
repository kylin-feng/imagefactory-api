"""Render docs/flow.png (billing-aware request flow) with Pillow.

Usage: python docs/generate_flow.py
Pillow is a development-only dependency and ships in requirements-dev.txt:
    pip install -r requirements-dev.txt
Requires a CJK font; the default path is Windows Microsoft YaHei. Set
IMAGE_FACTORY_FONT / IMAGE_FACTORY_FONT_BOLD to override.
"""
from __future__ import annotations

import os
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

WIDTH, HEIGHT = 1600, 760
BG = (11, 15, 20)
GRID = (20, 26, 34)
CARD = (17, 24, 33)
BORDER = (36, 46, 59)
BLUE = (88, 166, 255)
TEXT = (240, 246, 252)
MUTED = (139, 148, 158)
DIM = (110, 118, 129)


def font(path: str, size: int, fallback: str) -> ImageFont.FreeTypeFont:
    for candidate in (path, fallback):
        if candidate and Path(candidate).exists():
            return ImageFont.truetype(candidate, size)
    return ImageFont.load_default()


FONT_REG = os.getenv(
    "IMAGE_FACTORY_FONT", r"C:\Windows\Fonts\msyh.ttc"
)
FONT_BOLD = os.getenv(
    "IMAGE_FACTORY_FONT_BOLD", r"C:\Windows\Fonts\msyhbd.ttc"
)
FONT_MONO = os.getenv("IMAGE_FACTORY_FONT_MONO", r"C:\Windows\Fonts\consola.ttf")


def draw_grid(draw: ImageDraw.ImageDraw) -> None:
    for x in range(0, WIDTH, 40):
        draw.line([(x, 0), (x, HEIGHT)], fill=GRID, width=1)
    for y in range(0, HEIGHT, 40):
        draw.line([(0, y), (WIDTH, y)], fill=GRID, width=1)


def rounded_card(draw: ImageDraw.ImageDraw, box, radius=18) -> None:
    draw.rounded_rectangle(box, radius=radius, fill=CARD, outline=BORDER, width=1)


def main() -> None:
    image = Image.new("RGB", (WIDTH, HEIGHT), BG)
    draw = ImageDraw.Draw(image)
    draw_grid(draw)

    regular = font(FONT_REG, 22, FONT_MONO)
    small = font(FONT_REG, 16, FONT_MONO)
    title_font = font(FONT_BOLD, 56, FONT_REG)
    tag_font = font(FONT_MONO, 15, FONT_REG)
    number_font = font(FONT_MONO, 20, FONT_REG)
    card_title = font(FONT_BOLD, 30, FONT_REG)
    mono_small = font(FONT_MONO, 14, FONT_REG)

    draw.text((80, 66), "I M A G E F A C T O R Y   A P I", font=tag_font, fill=MUTED)
    draw.text((80, 100), "一次生成请求的完整链路", font=title_font, fill=TEXT)
    draw.text(
        (82, 178),
        "参数校验 → 预扣积分 → 异步生成 → 轮询 → 成功结算 / 失败退款",
        font=regular,
        fill=MUTED,
    )

    cards = [
        ("01", "提交", "prompt + size + template", "校验参数与幂等键", "POST /api/generate"),
        ("02", "预扣", "credits -3，任务落库", "扣分与建任务同一事务", "credits_log / imgf_tasks"),
        ("03", "生成", "DashScope 异步任务", "记录 provider task id", "X-DashScope-Async"),
        ("04", "轮询", "GET /api/task?id=...", "校验归属，读取状态", "owner check"),
        ("05", "结算 / 退款", "成功：settle 流水", "失败或超时：+3 退回", "conditional update"),
    ]

    margin = 80
    gap = 24
    card_w = (WIDTH - margin * 2 - gap * 4) // 5
    card_h = 336
    top = 240
    arrow_y = top + 150

    for index, (number, heading, line1, line2, footer) in enumerate(cards):
        x = margin + index * (card_w + gap)
        rounded_card(draw, (x, top, x + card_w, top + card_h))
        draw.text((x + 28, top + 28), number, font=number_font, fill=BLUE)
        draw.text((x + 28, top + 86), heading, font=card_title, fill=TEXT)
        draw.text((x + 28, top + 146), line1, font=small, fill=MUTED)
        draw.text((x + 28, top + 176), line2, font=small, fill=MUTED)
        draw.line(
            [(x + 28, top + card_h - 58), (x + card_w - 28, top + card_h - 58)],
            fill=BORDER,
            width=1,
        )
        draw.text(
            (x + 28, top + card_h - 42), footer, font=mono_small, fill=DIM
        )
        if index < len(cards) - 1:
            start = x + card_w + 4
            end = x + card_w + gap - 4
            draw.line([(start, arrow_y), (end, arrow_y)], fill=BLUE, width=2)
            draw.polygon(
                [(end, arrow_y), (end - 8, arrow_y - 5), (end - 8, arrow_y + 5)],
                fill=BLUE,
            )

    draw.text(
        (80, HEIGHT - 56),
        "imagefactory-api  ·  MIT  ·  atomic pre-charge, settlement and refund",
        font=mono_small,
        fill=DIM,
    )

    output = Path(__file__).resolve().parent / "flow.png"
    image.save(output, format="PNG", optimize=True)
    print(f"wrote {output}")


if __name__ == "__main__":
    main()
