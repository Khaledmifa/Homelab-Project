import math
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

COVER_PATH = Path("/opt/adhan-tv/media/adhan-cover.png")


def ensure_adhan_cover(force: bool = False) -> Path:
    COVER_PATH.parent.mkdir(parents=True, exist_ok=True)
    if COVER_PATH.exists() and not force:
        return COVER_PATH

    width, height = 1920, 1080
    img = Image.new("RGB", (width, height), (6, 36, 30))
    draw = ImageDraw.Draw(img)

    # Vertical emerald gradient
    for y in range(height):
        t = y / (height - 1)
        r = int(5 + 9 * (1 - abs(t - 0.45) * 1.4))
        g = int(28 + 30 * (1 - abs(t - 0.45) * 1.3))
        b = int(24 + 22 * (1 - abs(t - 0.45) * 1.3))
        draw.line([(0, y), (width, y)], fill=(max(4, r), max(22, g), max(18, b)))

    gold = (212, 175, 55)
    soft_gold = (165, 134, 48)
    cx, cy = width // 2, int(height * 0.42)

    # Subtle outer frame
    draw.rectangle([56, 56, width - 56, height - 56], outline=soft_gold, width=3)
    draw.rectangle([74, 74, width - 74, height - 74], outline=(30, 92, 76), width=2)

    # Islamic 8-point star (Rub el Hizb) geometry
    size = 155
    half = size
    sq1 = [
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
    ]
    diag = int(half * math.sqrt(2))
    sq2 = [
        (cx, cy - diag),
        (cx + diag, cy),
        (cx, cy + diag),
        (cx - diag, cy),
    ]
    draw.polygon(sq1, outline=gold, width=4)
    draw.polygon(sq2, outline=gold, width=4)

    # Crescent inside
    draw.ellipse([cx - 82, cy - 82, cx + 82, cy + 82], fill=gold)
    draw.ellipse([cx - 52, cy - 95, cx + 102, cy + 65], fill=(10, 50, 40))

    # Clean Latin title using DejaVu Sans if present
    font_paths = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
        "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    ]
    font_big = None
    font_small = None
    for fp in font_paths:
        if Path(fp).exists():
            font_big = ImageFont.truetype(fp, 68)
            font_small = ImageFont.truetype(fp, 34)
            break
    if font_big is None:
        font_big = ImageFont.load_default()
        font_small = ImageFont.load_default()

    title = "ADHAN TIME"
    sub = "HAYYA 'ALA AS-SALAH"
    tb = draw.textbbox((0, 0), title, font=font_big)
    sb = draw.textbbox((0, 0), sub, font=font_small)
    draw.text(((width - (tb[2] - tb[0])) // 2, cy + 255), title, fill=gold, font=font_big)
    draw.text(((width - (sb[2] - sb[0])) // 2, cy + 345), sub, fill=(220, 232, 226), font=font_small)

    img.save(COVER_PATH, format="PNG")
    return COVER_PATH
