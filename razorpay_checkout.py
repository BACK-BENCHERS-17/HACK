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


def _find_qr_bbox_via_finder_patterns(gray_img):
    """Locate exact (x0, y0, x1, y1) of a QR code via its 3 iconic 1:1:3:1:1 finder squares.

    Works on ANY Razorpay poster layout (tall, wide, square, dark header, UPI logos footer,
    rounded card, or 'Powered by Razorpay' strip) with zero extra dependencies.
    """
    from PIL import Image

    w, h = gray_img.size
    scale = min(1.0, 640.0 / float(max(w, h)))
    sw = max(1, int(round(w * scale)))
    sh = max(1, int(round(h * scale)))
    small = gray_img.resize((sw, sh), Image.Resampling.BILINEAR)
    px = small.load()

    # Global threshold halfway between dark & light percentiles (robust on colored headers)
    hist = small.histogram()
    total = sw * sh
    dark_sum = 0
    p10 = 0
    for i, c in enumerate(hist):
        dark_sum += c
        if dark_sum >= total * 0.10:
            p10 = i
            break
    light_sum = 0
    p90 = 255
    for i in range(255, -1, -1):
        light_sum += hist[i]
        if light_sum >= total * 0.10:
            p90 = i
            break
    thresh = max(80, min(180, (p10 + p90) // 2))

    def _is_finder_ratio(counts):
        total_w = sum(counts)
        if total_w < 7:
            return False
        unit = total_w / 7.0
        var = unit * 0.62
        return (
            abs(counts[0] - unit) < var
            and abs(counts[1] - unit) < var
            and abs(counts[2] - 3.0 * unit) < (var * 2.2)
            and abs(counts[3] - unit) < var
            and abs(counts[4] - unit) < var
        )

    def _check_vertical(cx: int, cy: int, est_size: float) -> bool:
        if cx < 0 or cx >= sw or cy < 0 or cy >= sh:
            return False
        if px[cx, cy] >= thresh:
            return False
        max_run = int(max(12, est_size * 1.4))
        # Walk up and down from center black run
        y_top = cy
        while y_top > 0 and px[cx, y_top - 1] < thresh and (cy - y_top) < max_run:
            y_top -= 1
        y_bot = cy
        while y_bot < sh - 1 and px[cx, y_bot + 1] < thresh and (y_bot - cy) < max_run:
            y_bot += 1
        b2 = y_bot - y_top + 1

        # White above
        y = y_top - 1
        w1 = 0
        while y >= 0 and px[cx, y] >= thresh and w1 < max_run:
            w1 += 1
            y -= 1
        # Black above
        b1 = 0
        while y >= 0 and px[cx, y] < thresh and b1 < max_run:
            b1 += 1
            y -= 1
        # White below
        y = y_bot + 1
        w2 = 0
        while y < sh and px[cx, y] >= thresh and w2 < max_run:
            w2 += 1
            y += 1
        # Black below
        b3 = 0
        while y < sh and px[cx, y] < thresh and b3 < max_run:
            b3 += 1
            y += 1
        counts = (b1, w1, b2, w2, b3)
        if not all(c > 0 for c in counts):
            return False
        if not _is_finder_ratio(counts):
            return False
        v_size = sum(counts)
        return 0.6 <= (v_size / max(1.0, est_size)) <= 1.6

    raw_hits = []
    # Scan every 2nd row for speed while still hitting every finder square many times
    for y in range(0, sh, 2):
        # Build black/white run list starting at black runs
        runs = []
        cur_dark = px[0, y] < thresh
        run_len = 1
        run_start = 0
        for x in range(1, sw):
            d = px[x, y] < thresh
            if d == cur_dark:
                run_len += 1
            else:
                runs.append((cur_dark, run_start, run_len))
                cur_dark = d
                run_start = x
                run_len = 1
        runs.append((cur_dark, run_start, run_len))

        for i in range(len(runs) - 4):
            r0, r1, r2, r3, r4 = runs[i:i + 5]
            if not (r0[0] and not r1[0] and r2[0] and not r3[0] and r4[0]):
                continue
            counts = (r0[2], r1[2], r2[2], r3[2], r4[2])
            if not _is_finder_ratio(counts):
                continue
            size = sum(counts)
            if size < sw * 0.04 or size > sw * 0.45:
                continue
            cx = r2[1] + r2[2] // 2
            if _check_vertical(cx, y, size):
                raw_hits.append((float(cx), float(y), float(size)))

    if len(raw_hits) < 3:
        return None

    # Cluster nearby hits into distinct finder centers
    clusters = []
    for hx, hy, hs in raw_hits:
        matched = False
        for cl in clusters:
            dist = ((hx - cl[0]) ** 2 + (hy - cl[1]) ** 2) ** 0.5
            if dist < max(10.0, cl[2] * 0.55):
                n = cl[3] + 1
                cl[0] = (cl[0] * cl[3] + hx) / n
                cl[1] = (cl[1] * cl[3] + hy) / n
                cl[2] = (cl[2] * cl[3] + hs) / n
                cl[3] = n
                matched = True
                break
        if not matched:
            clusters.append([hx, hy, hs, 1])

    # Keep strong clusters (seen multiple scanlines)
    strong = [c for c in clusters if c[3] >= 2]
    if len(strong) < 3:
        strong = sorted(clusters, key=lambda c: c[3], reverse=True)[:6]
    if len(strong) < 3:
        return None

    # Pick the best triplet forming an upright QR L-shape (equal side lengths & finder sizes)
    best = None
    best_score = -1.0
    m = min(len(strong), 12)
    top = sorted(strong, key=lambda c: c[3], reverse=True)[:m]
    for i in range(m):
        for j in range(i + 1, m):
            for k in range(j + 1, m):
                pts = [top[i], top[j], top[k]]
                s_min = min(p[2] for p in pts)
                s_max = max(p[2] for p in pts)
                if s_max / max(1.0, s_min) > 1.45:
                    continue
                d_ij = ((pts[0][0] - pts[1][0]) ** 2 + (pts[0][1] - pts[1][1]) ** 2) ** 0.5
                d_jk = ((pts[1][0] - pts[2][0]) ** 2 + (pts[1][1] - pts[2][1]) ** 2) ** 0.5
                d_ki = ((pts[2][0] - pts[0][0]) ** 2 + (pts[2][1] - pts[0][1]) ** 2) ** 0.5
                dists = sorted([d_ij, d_jk, d_ki])
                leg1, leg2, hyp = dists
                if leg1 < s_max * 1.6:
                    continue
                # Right-isosceles check: leg1 ≈ leg2 and hyp ≈ sqrt(2) * leg
                if leg2 / max(1.0, leg1) > 1.18:
                    continue
                exp_hyp = ((leg1 ** 2 + leg2 ** 2) ** 0.5)
                if abs(hyp - exp_hyp) / max(1.0, exp_hyp) > 0.14:
                    continue
                support = sum(p[3] for p in pts)
                score = support * 100.0 + leg1
                if score > best_score:
                    best_score = score
                    best = pts

    if not best:
        return None

    avg_size = sum(p[2] for p in best) / 3.0
    half = avg_size / 2.0
    x0 = int(round((min(p[0] for p in best) - half) / scale))
    y0 = int(round((min(p[1] for p in best) - half) / scale))
    x1 = int(round((max(p[0] for p in best) + half) / scale))
    y1 = int(round((max(p[1] for p in best) + half) / scale))
    if (x1 - x0) < 80 or (y1 - y0) < 80:
        return None
    return (max(0, x0), max(0, y0), min(w, x1), min(h, y1))


def _extract_pure_qr_png(image_bytes: bytes) -> bytes:
    """Crop a branded Razorpay UPI QR poster down to ONLY the pure QR code PNG.

    Primary method uses exact 1:1:3:1:1 QR finder-pattern localization so headers,
    payee names, Razorpay branding, UPI logo footers, and shadows are ALWAYS stripped.
    Falls back to a row/column transition band scan, then safely returns ``image_bytes``
    if the input is not a parseable image.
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
    if w < 120 or h < 120:
        return image_bytes

    def _finish_crop(box):
        x0, y0, x1, y1 = box
        side = max(x1 - x0, y1 - y0)
        pad = max(3, int(round(side * 0.02)))
        cx = (x0 + x1) // 2
        cy = (y0 + y1) // 2
        half = (side // 2) + pad
        quiet = max(32, int(round(side * 0.08)))
        src = Image.open(BytesIO(image_bytes)).convert("RGB")
        # Pad with pure white if crop touches edge
        crop_box = (max(0, cx - half), max(0, cy - half), min(w, cx + half), min(h, cy + half))
        qr_crop = src.crop(crop_box)
        canvas = Image.new("RGB", (qr_crop.width + quiet * 2, qr_crop.height + quiet * 2), "white")
        canvas.paste(qr_crop, (quiet, quiet))
        canvas = canvas.resize((900, 900), Image.Resampling.NEAREST)
        out = BytesIO()
        canvas.save(out, format="PNG", optimize=True)
        return out.getvalue()

    # Strategy 1: Exact 3-finder-pattern bounding box (immune to ANY branding/text!)
    finder_box = _find_qr_bbox_via_finder_patterns(img)
    if finder_box is not None:
        return _finish_crop(finder_box)

    # Strategy 2: Fallback row/column transition band scan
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
