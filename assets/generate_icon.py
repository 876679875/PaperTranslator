"""使用 Pillow 生成多分辨率应用图标（PNG + ICO）。"""

from __future__ import annotations

from pathlib import Path

from PIL import Image, ImageDraw, ImageFont


def _load_font(size: int, bold: bool = True) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\segoeuib.ttf",
        r"C:\Windows\Fonts\arialbd.ttf",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def generate_icons(assets_dir: Path) -> tuple[Path, Path]:
    assets_dir.mkdir(parents=True, exist_ok=True)
    # 2x 超采样绘制再 LANCZOS 缩放到 256px，确保边缘抗锯齿锐利
    scale = 2
    size = 256 * scale
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    s = lambda v: v * scale

    # 深蓝圆角背景卡片
    draw.rounded_rectangle((s(12), s(12), s(244), s(244)), radius=s(48), fill=(25, 92, 199, 255))
    draw.rounded_rectangle(
        (s(18), s(18), s(238), s(238)), radius=s(42), outline=(120, 182, 255, 160), width=s(3)
    )

    # 左页（英文原文页）与右页（中文译文页）
    draw.rounded_rectangle((s(36), s(46), s(126), s(206)), radius=s(14), fill=(255, 255, 255, 248))
    draw.rounded_rectangle((s(130), s(46), s(220), s(206)), radius=s(14), fill=(226, 241, 255, 250))
    draw.line((s(128), s(52), s(128), s(200)), fill=(25, 92, 199, 180), width=s(4))

    # 左页 "A" 与文本线
    font_en = _load_font(s(66), bold=True)
    draw.text((s(57), s(62)), "A", fill=(25, 92, 199, 255), font=font_en)
    for y in (150, 168, 184):
        draw.rounded_rectangle((s(50), s(y), s(112), s(y + 7)), radius=s(3), fill=(180, 202, 232, 255))

    # 右页 "文" 与文本线
    font_zh = _load_font(s(60), bold=True)
    draw.text((s(146), s(64)), "文", fill=(15, 118, 110, 255), font=font_zh)
    for y in (150, 168, 184):
        draw.rounded_rectangle((s(144), s(y), s(206), s(y + 7)), radius=s(3), fill=(140, 196, 192, 255))

    # 底部翠绿徽章 + 纯矢量双向箭头（不依赖字体字形）
    draw.rounded_rectangle((s(92), s(184), s(164), s(226)), radius=s(18), fill=(16, 185, 129, 255))
    # 上方右箭头 ->
    draw.line((s(108), s(198), s(142), s(198)), fill=(255, 255, 255, 255), width=s(4))
    draw.polygon(
        [(s(140), s(191)), (s(151), s(198)), (s(140), s(205))],
        fill=(255, 255, 255, 255),
    )
    # 下方左箭头 <-
    draw.line((s(114), s(212), s(148), s(212)), fill=(255, 255, 255, 255), width=s(4))
    draw.polygon(
        [(s(116), s(205)), (s(105), s(212)), (s(116), s(219))],
        fill=(255, 255, 255, 255),
    )

    img = img.resize((256, 256), Image.Resampling.LANCZOS)
    png_path = assets_dir / "app_icon.png"
    ico_path = assets_dir / "app_icon.ico"
    img.save(png_path, format="PNG")
    img.save(
        ico_path,
        format="ICO",
        sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)],
    )
    return png_path, ico_path


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    png, ico = generate_icons(root / "assets")
    print(f"已生成图标：{png} / {ico}")
