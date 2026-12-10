import io
from pathlib import Path

import pillow_heif
import pytest
from PIL import Image, ImageDraw
from reportlab.pdfgen import canvas


def _scan_image(text: str, size=(800, 400)) -> Image.Image:
    img = Image.new("RGB", size, "white")
    ImageDraw.Draw(img).text((40, 40), text, fill="black")
    return img


def _bomb_png() -> bytes:
    buf = io.BytesIO()
    Image.new("1", (12000, 12000)).save(buf, "PNG")  # 144 MP, compresses to a few KB
    return buf.getvalue()


@pytest.fixture
def docs(tmp_path) -> Path:
    d = tmp_path / "docs"
    d.mkdir()
    c = canvas.Canvas(str(d / "text_invoice.pdf"))
    c.drawString(72, 750, "Invoice 1042 - Oil change and filter replacement, total 89.50 USD")
    c.save()
    _scan_image("Invoice 1042 Oil change 89.50").save(d / "scanned.pdf", "PDF", resolution=100)
    pillow_heif.register_heif_opener()
    _scan_image("Receipt", (3000, 2000)).save(d / "receipt.heic", format="HEIF")
    Image.effect_noise((6000, 4000), 60).convert("RGB").save(d / "big.jpg", quality=95)
    pages = [_scan_image(f"page {i}") for i in range(12)]
    pages[0].save(d / "long_scan.pdf", "PDF", save_all=True, append_images=pages[1:])
    (d / "broken.pdf").write_bytes(b"%PDF-1.4\nthis is not a pdf at all")
    (d / "bomb.png").write_bytes(_bomb_png())
    return d
