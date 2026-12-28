"""Create and verify Razorpay UPI QR-code payments."""

from datetime import datetime, timedelta, timezone
from io import BytesIO
import time

import razorpay
import requests


class PaymentAuthenticationError(Exception):
    pass


class PaymentConfigurationError(Exception):
    pass


class PaymentProviderError(Exception):
    pass


class _StatusTrackingSession(requests.Session):
    def __init__(self):
        super().__init__()
        self.last_status_code = None

    def request(self, method, url, **kwargs):
        response = super().request(method, url, **kwargs)
        self.last_status_code = response.status_code
        return response


def _client(key_id, key_secret):
    if not key_id or not key_secret:
        raise PaymentConfigurationError
    return razorpay.Client(
        auth=(key_id, key_secret),
        session=_StatusTrackingSession(),
    )


def _call_api(client, session, operation):
    try:
        return operation()
    except Exception as exc:
        if session.last_status_code in (401, 403):
            raise PaymentAuthenticationError from exc
        raise PaymentProviderError from exc


def validate_credentials(key_id, key_secret):
    client = _client(key_id, key_secret)
    response = _call_api(
        client,
        client.session,
        lambda: client.qrcode.all({"count": 1}),
    )
    if not isinstance(response, dict):
        raise PaymentProviderError
    return True


def _extract_pure_qr_png(image_bytes: bytes) -> bytes:
    """Crop a branded Razorpay UPI QR poster down to ONLY the pure QR code PNG.

    Safely returns ``image_bytes`` unchanged if it is not a parseable poster,
    is already a clean square QR, or if no confident QR matrix is detected.
    """
    try:
        from PIL import Image
    except Exception:
        return image_bytes
    try:
        img = Image.open(BytesIO(image_bytes)).convert("L")
    except Exception:
        return image_bytes

    w, h = img.size
    if w < 180 or h < 180:
        return image_bytes
    # Already roughly square with no large poster header/footer
    if 0.9 <= (w / float(h)) <= 1.12 and w <= 1000:
        return image_bytes

    # Downsample moderately for fast row/column transition scanning while preserving QR modules
    scale = min(1.0, 800.0 / float(max(w, h)))
    sw = max(1, int(w * scale))
    sh = max(1, int(h * scale))
    small = img.resize((sw, sh), Image.Resampling.NEAREST)
    px = small.load()

    def _row_transitions(y: int) -> int:
        prev = px[0, y] < 128
        count = 0
        for x in range(1, sw):
            cur = px[x, y] < 128
            if cur != prev:
                count += 1
                prev = cur
        return count

    row_scores = [_row_transitions(y) for y in range(sh)]
    peak_row = max(row_scores) if row_scores else 0
    if peak_row < 12:
        return image_bytes

    # Keep the tallest contiguous band of high-transition rows (the QR matrix itself)
    row_thresh = max(8, int(peak_row * 0.30))
    best_band = (0, 0)
    cur_start = None
    gap = 0
    max_gap = max(2, int(sh * 0.015))
    for y, sc in enumerate(row_scores):
        if sc >= row_thresh:
            if cur_start is None:
                cur_start = y
            gap = 0
        elif cur_start is not None:
            gap += 1
            if gap > max_gap:
                end_y = y - gap + 1
                if (end_y - cur_start) > (best_band[1] - best_band[0]):
                    best_band = (cur_start, end_y)
                cur_start = None
                gap = 0
    if cur_start is not None:
        end_y = sh - gap
        if (end_y - cur_start) > (best_band[1] - best_band[0]):
            best_band = (cur_start, end_y)

    y0_s, y1_s = best_band
    if (y1_s - y0_s) < int(sw * 0.22):
        return image_bytes

    # Scan columns inside that row band for dark pixels belonging to the QR matrix
    x_scores = []
    for x in range(sw):
        prev = px[x, y0_s] < 128
        count = 0
        for y in range(y0_s + 1, y1_s):
            cur = px[x, y] < 128
            if cur != prev:
                count += 1
                prev = cur
        x_scores.append(count)
    peak_col = max(x_scores) if x_scores else 0
    if peak_col < 10:
        return image_bytes
    col_thresh = max(6, int(peak_col * 0.25))
    active_xs = [x for x, sc in enumerate(x_scores) if sc >= col_thresh]
    if not active_xs:
        return image_bytes

    x0_s, x1_s = active_xs[0], active_xs[-1] + 1
    bw = x1_s - x0_s
    bh = y1_s - y0_s
    ratio = bw / float(max(1, bh))
    if not (0.78 <= ratio <= 1.28):
        return image_bytes

    # Map back to original resolution and pad symmetrically into a clean white-bordered square
    x0 = int(x0_s / scale)
    y0 = int(y0_s / scale)
    x1 = int(x1_s / scale)
    y1 = int(y1_s / scale)
    side = max(x1 - x0, y1 - y0)
    cx = (x0 + x1) // 2
    cy = (y0 + y1) // 2
    half = side // 2
    quiet = max(24, int(side * 0.08))

    src = Image.open(BytesIO(image_bytes)).convert("RGB")
    crop_box = (
        max(0, cx - half),
        max(0, cy - half),
        min(w, cx + half),
        min(h, cy + half),
    )
    qr_crop = src.crop(crop_box)
    canvas = Image.new("RGB", (qr_crop.width + quiet * 2, qr_crop.height + quiet * 2), "white")
    canvas.paste(qr_crop, (quiet, quiet))
    canvas = canvas.resize((900, 900), Image.Resampling.NEAREST)
    out = BytesIO()
    canvas.save(out, format="PNG", optimize=True)
    return out.getvalue()


def create_qr_code(amount, key_id, key_secret, name, description):
    if isinstance(amount, bool) or not isinstance(amount, int) or amount < 100:
        raise ValueError("Amount must be an integer of at least 100 paise.")

    client = _client(key_id, key_secret)
    close_by = int(time.time()) + 16 * 60
    qr_code = _call_api(
        client,
        client.session,
        lambda: client.qrcode.create({
            "type": "upi_qr",
            "name": name[:40],
            "usage": "single_use",
            "fixed_amount": True,
            "payment_amount": amount,
            "description": description[:255],
            "close_by": close_by,
        }),
    )
    if not isinstance(qr_code, dict) or not qr_code.get("id"):
        raise PaymentProviderError

    image_url = qr_code.get("image_url")
    if not isinstance(image_url, str) or not image_url.startswith("https://"):
        raise PaymentProviderError
    try:
        response = requests.get(image_url, timeout=(3, 10))
        response.raise_for_status()
        image = response.content
        if not response.headers.get("Content-Type", "").lower().startswith("image/"):
            raise PaymentProviderError
        if not image or len(image) > 2_000_000:
            raise PaymentProviderError
    except PaymentProviderError:
        raise
    except Exception as exc:
        raise PaymentProviderError from exc

    return {
        "id": qr_code["id"],
        "image": _extract_pure_qr_png(image),
        "close_by": close_by,
    }


def close_qr_code(qr_code_id, key_id, key_secret):
    client = _client(key_id, key_secret)
    return _call_api(
        client,
        client.session,
        lambda: client.qrcode.close(qr_code_id),
    )


def verify_qr_payment(qr_code_id, expected_amount, key_id, key_secret):
    client = _client(key_id, key_secret)
    response = _call_api(
        client,
        client.session,
        lambda: client.qrcode.fetch_all_payments(qr_code_id, {"count": 100}),
    )
    payments = response.get("items") if isinstance(response, dict) else None
    if not isinstance(payments, list):
        raise PaymentProviderError

    for payment in payments:
        if (
            not isinstance(payment, dict)
            or payment.get("status") != "captured"
            or payment.get("amount") != expected_amount
            or payment.get("currency") != "INR"
            or payment.get("qr_code_id") not in (None, qr_code_id)
        ):
            continue
        payment_id = payment.get("id")
        if not payment_id:
            continue
        acquirer_data = payment.get("acquirer_data")
        acquirer_data = acquirer_data if isinstance(acquirer_data, dict) else {}
        reference = acquirer_data.get("rrn") or acquirer_data.get("upi_transaction_id") or payment_id
        created_at = payment.get("created_at")
        if isinstance(created_at, int):
            payment_time = datetime.fromtimestamp(
                created_at, timezone.utc
            ).astimezone(timezone(timedelta(hours=5, minutes=30))).strftime(
                "%d %b %Y, %I:%M %p IST"
            )
        else:
            payment_time = ""
        return {
            "verified": True,
            "status": "verified",
            "utr": str(reference),
            "transaction_id": str(payment_id),
            "sender_name": "Razorpay UPI",
            "payment_time_ist": payment_time,
        }

    return {
        "verified": False,
        "status": "pending",
        "message": "Razorpay has not captured a matching payment yet.",
    }
