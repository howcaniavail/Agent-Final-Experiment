"""确定生成 M6A 合成图像夹具；不含任何真实个人数据。"""
from pathlib import Path

from PIL import Image, ImageEnhance

ROOT = Path(__file__).resolve().parent / "fixtures"
ROOT.mkdir(parents=True, exist_ok=True)

image = Image.new("RGB", (18, 12))
for y in range(12):
    for x in range(18):
        image.putpixel((x, y), ((x * 37) % 256, (y * 53) % 256,
                                ((x + y) * 29) % 256))
image.save(ROOT / "fixed.png", format="PNG", optimize=False)
ImageEnhance.Brightness(image).enhance(0.72).save(
    ROOT / "brightness.png", format="PNG", optimize=False)
image.convert("RGBA").save(ROOT / "rgba.png", format="PNG", optimize=False)
image.convert("P", palette=Image.Palette.ADAPTIVE, colors=32).save(
    ROOT / "palette.png", format="PNG", optimize=False)
image.save(ROOT / "fixed.jpg", format="JPEG", quality=95, subsampling=0)

oriented = Image.new("RGB", (18, 12))
for y in range(12):
    for x in range(18):
        oriented.putpixel((x, y), (255 if x < 9 else 0, 0, 0))
exif = Image.Exif()
exif[274] = 6
oriented.save(ROOT / "exif-6.jpg", format="JPEG", quality=100,
              subsampling=0, exif=exif)
