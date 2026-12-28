"""QR code generation for branded UPI payments."""

from __future__ import annotations

from decimal import Decimal
from io import BytesIO
from urllib.parse import urlencode, quote
import os

import qrcode
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from qrcode.constants import ERROR_CORRECT_H

from .utils import format_amount


def build_upi_uri(*, upi_id: str, payee_name: str, amount: Decimal, purpose: str) -> str:
    """Build a UPI URI for the payment."""

    query = urlencode(
        {
            "pa": upi_id,
            "pn": payee_name,
            "am": format_amount(amount),
            "cu": "INR",
            "tn": purpose,
        },
        quote_via=quote,
    )
    return f"upi://pay?{query}"


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    font_candidates = [
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/truetype/liberation2/LiberationSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/liberation2/LiberationSans-Regular.ttf",
    ]
    for path in font_candidates:
        if os.path.exists(path):
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _text_size(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    x_center: int,
    y: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: str = "#111111",
) -> int:
    text_width, text_height = _text_size(draw, text, font)
    x = x_center - text_width // 2
    draw.text((x, y), text, font=font, fill=fill)
    return text_height


def _draw_badge(draw: ImageDraw.ImageDraw, x: int, y: int, width: int, height: int, text: str, font: ImageFont.ImageFont) -> None:
    draw.rounded_rectangle((x, y, x + width, y + height), radius=height // 2, fill="#EAF2FF", outline="#C9DAFF", width=2)
    text_width, text_height = _text_size(draw, text, font)
    draw.text((x + (width - text_width) // 2, y + (height - text_height) // 2 - 2), text, font=font, fill="#1849A9")


def generate_branded_qr(
    *,
    brand_name: str,
    payee_name: str,
    amount: Decimal,
    upi_uri: str,
    purpose: str,
    upi_id: str,
) -> bytes:
    """Generate a clean, pure scannable UPI QR code PNG (QR only, no text card)."""

    qr = qrcode.QRCode(
        version=None,
        error_correction=ERROR_CORRECT_H,
        box_size=14,
        border=3,
    )
    qr.add_data(upi_uri)
    qr.make(fit=True)
    qr_image = qr.make_image(fill_color="black", back_color="white").convert("RGB")
    qr_image = qr_image.resize((900, 900), Image.Resampling.NEAREST)

    output = BytesIO()
    qr_image.save(output, format="PNG", optimize=True)
    return output.getvalue()
