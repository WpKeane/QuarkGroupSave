#!/usr/bin/env python3
"""QuarkGroupSave（夸克快存）图标生成器：超采样 PIL 绘制，输出 PNG（SVG 见 assets/icon.svg）。
依赖 Pillow（仅生成图标时需要，非运行时依赖）：python3 -m pip install pillow
用法：python3 tools/make_icon.py [输出目录，默认 dist/icon_proposal]
"""
import os
import sys
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent.parent
OUT = sys.argv[1] if len(sys.argv) > 1 else str(ROOT / "dist" / "icon_proposal")
os.makedirs(OUT, exist_ok=True)
S = 4
N = 256 * S


def px(v):
    return int(round(v * S))


def rounded_rect_mask(size, radius):
    m = Image.new("L", (size, size), 0)
    d = ImageDraw.Draw(m)
    d.rounded_rectangle([0, 0, size - 1, size - 1], radius=px(radius), fill=255)
    return m


def build():
    # 背景：圆角方形渐变蓝（承接前端品牌色 #2563eb）
    grad = Image.new("RGBA", (N, N))
    gp = grad.load()
    c0, c1 = (59, 130, 246), (29, 78, 216)
    for y in range(N):
        t = y / (N - 1)
        for x in range(N):
            u = (x / (N - 1)) * 0.35 + t * 0.65
            gp[x, y] = tuple(int(c0[i] + (c1[i] - c0[i]) * u) for i in range(3)) + (255,)
    bg = Image.new("RGBA", (N, N), (0, 0, 0, 0))
    bg.paste(grad, (0, 0), rounded_rect_mask(N, 58))

    # 前景白色图层
    fg = Image.new("L", (N, N), 0)
    d = ImageDraw.Draw(fg)

    # 1) 群聊气泡 + 左下尾巴
    d.rounded_rectangle([px(64), px(44), px(192), px(120)], radius=px(26), fill=255)
    d.polygon([(px(88), px(112)), (px(74), px(138)), (px(114), px(118))], fill=255)

    # 气泡内三条消息点（挖空＝群聊资源列表）
    for x in (96, 128, 160):
        r = px(7)
        d.ellipse([px(x) - r, px(82) - r, px(x) + r, px(82) + r], fill=0)

    # 2) 向下粗箭头（自动转存）
    d.rounded_rectangle([px(120), px(128), px(136), px(164)], radius=px(4), fill=255)
    d.polygon([(px(98), px(152)), (px(158), px(152)), (px(128), px(190))], fill=255)

    # 3) U 形托盘（网盘入库归档）
    d.line([(px(88), px(194)), (px(88), px(208)), (px(168), px(208)), (px(168), px(194))],
           fill=255, width=px(13), joint="curve")
    for tx in (88, 168):
        r = px(6.5)
        d.ellipse([px(tx) - r, px(194) - r, px(tx) + r, px(194) + r], fill=255)
    d.rounded_rectangle([px(88), px(201), px(168), px(214)], radius=px(6.5), fill=255)
    d.rounded_rectangle([px(95), px(194), px(161), px(202)], radius=0, fill=0)

    white = Image.new("RGBA", (N, N), (255, 255, 255, 255))
    bg.paste(white, (0, 0), fg)

    for size in (256, 64):
        bg.resize((size, size), Image.Resampling.LANCZOS).save(os.path.join(OUT, f"icon_{size}.png"))
    bg.resize((512, 512), Image.Resampling.LANCZOS).save(os.path.join(OUT, "preview.png"))


SVG = '''<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 256 256" width="256" height="256">
  <defs>
    <linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">
      <stop offset="0" stop-color="#3b82f6"/>
      <stop offset="1" stop-color="#1d4ed8"/>
    </linearGradient>
    <mask id="bubble">
      <rect width="256" height="256" fill="#fff"/>
      <circle cx="96" cy="82" r="7" fill="#000"/>
      <circle cx="128" cy="82" r="7" fill="#000"/>
      <circle cx="160" cy="82" r="7" fill="#000"/>
    </mask>
  </defs>
  <rect width="256" height="256" rx="58" fill="url(#bg)"/>
  <g fill="#fff">
    <g mask="url(#bubble)">
      <rect x="64" y="44" width="128" height="76" rx="26"/>
      <path d="M88 112 L74 138 L114 118 Z"/>
    </g>
    <rect x="120" y="128" width="16" height="36" rx="4"/>
    <path d="M98 152h60l-30 38z"/>
    <path d="M88 194v14h80v-14" fill="none" stroke="#fff" stroke-width="13" stroke-linecap="round" stroke-linejoin="round"/>
  </g>
</svg>
'''

if __name__ == "__main__":
    build()
    with open(os.path.join(OUT, "icon.svg"), "w", encoding="utf-8") as f:
        f.write(SVG)
    print("generated:", sorted(os.listdir(OUT)))
