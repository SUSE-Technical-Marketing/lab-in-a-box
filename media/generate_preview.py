"""
The wide image a link to the documentation is previewed with (Open Graph and Twitter cards): the app icon, the
wordmark and the product's one-line description on the site's light background, 1200 x 630.

Composed with Pillow from media/brand/app-icon-512.png and media/brand/logo-text.png, so it follows them when they
are regenerated. Regenerate with:

    python3 media/generate_preview.py

Output: media/brand/link-preview.png, which docs/build_docs.py publishes with the other brand images.
"""
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

MEDIA = Path(__file__).resolve().parent
BRAND = MEDIA / "brand"
OUT_PATH = BRAND / "link-preview.png"
SIZE = (1200, 630)
BACKGROUND = "#eceef1"
INK = "#23272d"
ACCENT = "#12a99d"
TAGLINE = "Build complete IT labs\nfrom one JSON or YAML file"
MARGIN = 80
ICON_SIDE = 330
WORDMARK_WIDTH = 620


def scaled(image: Image.Image, width: int) -> Image.Image:
    """`image` resized to `width`, keeping its proportions."""
    return image.resize((width, round(image.height * width / image.width)), Image.LANCZOS)


def build() -> Image.Image:
    card = Image.new("RGB", SIZE, BACKGROUND)
    icon = scaled(Image.open(BRAND / "app-icon-512.png").convert("RGBA"), ICON_SIDE)
    card.paste(icon, (MARGIN, (SIZE[1] - icon.height) // 2), icon)
    left = MARGIN + ICON_SIDE + 60
    wordmark = scaled(Image.open(BRAND / "logo-text.png").convert("RGBA"), WORDMARK_WIDTH)
    top = 170
    card.paste(wordmark, (left, top), wordmark)
    draw = ImageDraw.Draw(card)
    rule = top + wordmark.height + 28
    draw.rectangle((left, rule, left + 96, rule + 8), fill=ACCENT)
    font = ImageFont.truetype(str(MEDIA / "fonts" / "IBMPlexMono-Bold.ttf"), 34)
    draw.multiline_text((left, rule + 40), TAGLINE, font=font, fill=INK, spacing=14)
    return card


if __name__ == "__main__":
    build().save(OUT_PATH, optimize=True)
    print("wrote {}".format(OUT_PATH.relative_to(MEDIA.parent)))
