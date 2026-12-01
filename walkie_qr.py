"""
Pure standard-library QR Code encoder (ISO/IEC 18004 Versions 1-3, EC Level M),
Walkie-Talkie friend QR payload helpers, and optional Pillow QR image helpers
for Desktop import/export. Zero native C or Android NDK dependencies.
"""

from walkie_friends import normalize_fixed_id

# GF(256) lookup tables with primitive polynomial x^8 + x^4 + x^3 + x^2 + 1 (0x11D)
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]

# Single-RS-block specs for EC Level M: (version, size, data_bytes, ec_bytes, align_pos)
_QR_SPECS_M = (
    (1, 21, 16, 10, ()),
    (2, 25, 28, 16, (18,)),
    (3, 29, 44, 26, (22,)),
)

_MASK_FNS = (
    lambda r, c: (r + c) % 2 == 0,
    lambda r, c: r % 2 == 0,
    lambda r, c: c % 3 == 0,
    lambda r, c: (r + c) % 3 == 0,
    lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
    lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
    lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
    lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
)


def format_friend_qr(fixed_id: str, name: str = "") -> str:
    """Format a compact WALKIE friend QR payload string."""
    fid = normalize_fixed_id(fixed_id)
    if not fid:
        raise ValueError("Valid 4-char Fixed ID required")
    clean_name = (name or "").replace(":", " ").replace("\n", " ").strip()[:20]
    return f"WALKIE:{fid}:{clean_name}" if clean_name else f"WALKIE:{fid}"


def parse_friend_qr(raw_text: str) -> tuple[str, str]:
    """Parse a scanned WALKIE QR payload or 4-char ID into (fixed_id, name)."""
    text = (raw_text or "").strip()
    if not text:
        return "", ""
    if text.upper().startswith("WALKIE:"):
        parts = text.split(":", 2)
        fid = normalize_fixed_id(parts[1] if len(parts) > 1 else "")
        if not fid:
            return "", ""
        name = parts[2].strip()[:24] if len(parts) > 2 else ""
        return fid, name
    fid = normalize_fixed_id(text)
    return (fid, "") if fid else ("", "")


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(ec_len: int) -> list[int]:
    poly = [1]
    for i in range(ec_len):
        nxt = [0] * (len(poly) + 1)
        root = _GF_EXP[i]
        for idx, coef in enumerate(poly):
            nxt[idx] ^= coef
            nxt[idx + 1] ^= _gf_mul(coef, root)
        poly = nxt
    return poly


def _rs_remainder(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_generator(ec_len)
    buf = list(data) + [0] * ec_len
    for i in range(len(data)):
        factor = buf[i]
        if factor != 0:
            for j in range(1, len(gen)):
                buf[i + j] ^= _gf_mul(gen[j], factor)
    return buf[len(data):]


def _encode_data_codewords(payload: bytes, data_bytes: int) -> list[int]:
    bits: list[int] = []

    def push_bits(val: int, count: int):
        for shift in range(count - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(payload), 8)
    for b in payload:
        push_bits(b, 8)
    capacity = data_bytes * 8
    term = min(4, capacity - len(bits))
    push_bits(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    codewords = []
    for i in range(0, len(bits), 8):
        val = 0
        for b in bits[i:i + 8]:
            val = (val << 1) | b
        codewords.append(val)
    pad_cycle = (0xEC, 0x11)
    idx = 0
    while len(codewords) < data_bytes:
        codewords.append(pad_cycle[idx & 1])
        idx += 1
    return codewords


def _format_bits_m(mask_idx: int) -> int:
    # EC Level M = 00; format = 5 data bits + 10 BCH bits XOR 0b101010000010010
    data = (0b00 << 3) | (mask_idx & 0x7)
    rem = data << 10
    gen = 0b10100110111
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= gen << shift
    return ((data << 10) | rem) ^ 0b101010000010010


def _penalty_score(mat: list[list[int]]) -> int:
    size = len(mat)
    score = 0
    dark_count = 0
    for r in range(size):
        row_run = col_run = 1
        for c in range(size):
            v = mat[r][c]
            dark_count += v
            if c > 0:
                if v == mat[r][c - 1]:
                    row_run += 1
                else:
                    if row_run >= 5:
                        score += 3 + (row_run - 5)
                    row_run = 1
                if mat[c][r] == mat[c - 1][r]:
                    col_run += 1
                else:
                    if col_run >= 5:
                        score += 3 + (col_run - 5)
                    col_run = 1
        if row_run >= 5:
            score += 3 + (row_run - 5)
        if col_run >= 5:
            score += 3 + (col_run - 5)
    for r in range(size - 1):
        for c in range(size - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    total = size * size
    pct_diff = abs((dark_count * 100) // total - 50) // 5
    return score + pct_diff * 10


def _build_base_matrix(version: int, size: int, align_pos: tuple[int, ...]):
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def set_fn(r: int, c: int, val: int):
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = val
            func[r][c] = True

    def place_finder(top: int, left: int):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    is_dark = (
                        0 <= dr <= 6 and 0 <= dc <= 6 and (
                            dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                        )
                    )
                    set_fn(r, c, 1 if is_dark else 0)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for ar in align_pos:
        for dr in range(-2, 3):
            for dc in range(-2, 3):
                is_dark = (abs(dr) == 2 or abs(dc) == 2 or (dr == 0 and dc == 0))
                set_fn(ar + dr, ar + dc, 1 if is_dark else 0)

    for i in range(8, size - 8):
        bit = 1 if i % 2 == 0 else 0
        if not func[6][i]:
            set_fn(6, i, bit)
        if not func[i][6]:
            set_fn(i, 6, bit)

    # Dark module + reserve format info areas
    set_fn(4 * version + 9, 8, 1)
    for i in range(9):
        if not func[8][i]:
            func[8][i] = True
        if not func[i][8]:
            func[i][8] = True
    for i in range(size - 8, size):
        func[8][i] = True
    for i in range(size - 7, size):
        func[i][8] = True
    return mat, func


def _apply_format_bits(mat: list[list[int]], fmt: int):
    size = len(mat)
    # 14..0 from MSB to LSB
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    coords_b = [
        (size - 1, 8), (size - 2, 8), (size - 3, 8), (size - 4, 8),
        (size - 5, 8), (size - 6, 8), (size - 7, 8),
        (8, size - 8), (8, size - 7), (8, size - 6), (8, size - 5),
        (8, size - 4), (8, size - 3), (8, size - 2), (8, size - 1),
    ]
    for idx in range(15):
        bit = (fmt >> (14 - idx)) & 1
        r1, c1 = coords_a[idx]
        r2, c2 = coords_b[idx]
        mat[r1][c1] = bit
        mat[r2][c2] = bit


def encode_qr_matrix(text: str) -> list[list[int]]:
    """Encode UTF-8 text into a scannable 2D QR module matrix (1=black, 0=white)."""
    payload = text.encode("utf-8")
    chosen = None
    for spec in _QR_SPECS_M:
        if len(payload) <= spec[2] - 2:
            chosen = spec
            break
    if chosen is None:
        raise ValueError("QR text too long (max 42 bytes)")

    version, size, data_bytes, ec_bytes, align_pos = chosen
    data_cw = _encode_data_codewords(payload, data_bytes)
    ec_cw = _rs_remainder(data_cw, ec_bytes)
    stream_bits: list[int] = []
    for cw in data_cw + ec_cw:
        for shift in range(7, -1, -1):
            stream_bits.append((cw >> shift) & 1)

    base_mat, func = _build_base_matrix(version, size, align_pos)

    # Zig-zag bit order coordinates
    data_coords: list[tuple[int, int]] = []
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    data_coords.append((r, c))
        upward = not upward
        col -= 2

    best_mat = None
    best_score = 10**9
    for mask_idx, mask_fn in enumerate(_MASK_FNS):
        cand = [row[:] for row in base_mat]
        for bit_i, (r, c) in enumerate(data_coords):
            bit = stream_bits[bit_i] if bit_i < len(stream_bits) else 0
            if mask_fn(r, c):
                bit ^= 1
            cand[r][c] = bit
        _apply_format_bits(cand, _format_bits_m(mask_idx))
        sc = _penalty_score(cand)
        if sc < best_score:
            best_score = sc
            best_mat = cand
    return best_mat


def save_qr_png(text: str, out_path: str, scale: int = 12, border: int = 4) -> str:
    """Render QR matrix to a sharp black-and-white PNG via Pillow (for Desktop export)."""
    from PIL import Image, ImageDraw
    mat = encode_qr_matrix(text)
    n = len(mat)
    dim = (n + border * 2) * scale
    img = Image.new("RGB", (dim, dim), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    for r in range(n):
        for c in range(n):
            if mat[r][c]:
                x0 = (c + border) * scale
                y0 = (r + border) * scale
                draw.rectangle((x0, y0, x0 + scale - 1, y0 + scale - 1), fill=(0, 0, 0))
    img.save(out_path, "PNG")
    return out_path


def _find_finder_runs_1d(line: list[int]) -> list[tuple[float, float]]:
    """Find candidate finder centers (center_idx, module_width) along a 1D binary scanline."""
    runs: list[tuple[int, int, int]] = []
    start = 0
    cur = line[0]
    for i in range(1, len(line)):
        if line[i] != cur:
            runs.append((cur, start, i - start))
            cur = line[i]
            start = i
    runs.append((cur, start, len(line) - start))

    hits = []
    for i in range(len(runs) - 4):
        c0, s0, w0 = runs[i]
        _, _, w1 = runs[i + 1]
        _, _, w2 = runs[i + 2]
        _, _, w3 = runs[i + 3]
        _, _, w4 = runs[i + 4]
        if c0 != 1:
            continue
        mod = (w0 + w1 + w2 + w3 + w4) / 7.0
        if mod < 1.0:
            continue
        tol = mod * 0.55
        if (abs(w0 - mod) < tol and abs(w1 - mod) < tol and abs(w2 - 3 * mod) < tol * 2.5
                and abs(w3 - mod) < tol and abs(w4 - mod) < tol):
            center = s0 + (w0 + w1 + w2 + w3 + w4) / 2.0
            hits.append((center, mod))
    return hits


def _decode_grid_matrix(grid: list[list[int]]) -> str:
    """Decode an extracted binary QR module grid generated by ISO 18004 Byte Mode."""
    size = len(grid)
    if size not in (21, 25, 29):
        return ""
    spec = {s[1]: s for s in _QR_SPECS_M}[size]
    version, _, data_bytes, ec_bytes, align_pos = spec

    # Read 15 format bits along top-left
    coords_a = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    raw_fmt = 0
    for r, c in coords_a:
        raw_fmt = (raw_fmt << 1) | grid[r][c]
    best_mask = 0
    best_dist = 99
    for m in range(8):
        expected = _format_bits_m(m)
        d = (raw_fmt ^ expected).bit_count()
        if d < best_dist:
            best_dist = d
            best_mask = m
    if best_dist > 4:
        return ""

    _, func = _build_base_matrix(version, size, align_pos)
    mask_fn = _MASK_FNS[best_mask]
    bits: list[int] = []
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if upward else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not func[r][c]:
                    b = grid[r][c] ^ (1 if mask_fn(r, c) else 0)
                    bits.append(b)
        upward = not upward
        col -= 2

    total_cw = data_bytes + ec_bytes
    if len(bits) < total_cw * 8:
        return ""
    cws = []
    for i in range(total_cw):
        val = 0
        for b in bits[i * 8:(i + 1) * 8]:
            val = (val << 1) | b
        cws.append(val)
    if any(_rs_remainder(cws[:data_bytes], ec_bytes)[k] != cws[data_bytes + k] for k in range(ec_bytes)):
        return ""

    # Parse Byte-mode payload
    data_bits = bits[:data_bytes * 8]
    mode = 0
    for b in data_bits[:4]:
        mode = (mode << 1) | b
    if mode != 0b0100:
        return ""
    length = 0
    for b in data_bits[4:12]:
        length = (length << 1) | b
    if length <= 0 or 12 + length * 8 > len(data_bits):
        return ""
    out = bytearray()
    for i in range(length):
        ch = 0
        for b in data_bits[12 + i * 8:12 + (i + 1) * 8]:
            ch = (ch << 1) | b
        out.append(ch)
    return out.decode("utf-8", errors="ignore")


def decode_qr_image_file(img_path: str) -> str:
    """Decode clean/screenshot Walkie QR PNG/JPG images on Desktop using Pillow."""
    from PIL import Image
    img = Image.open(img_path).convert("L")
    w, h = img.size
    if max(w, h) > 900:
        ratio = 900.0 / max(w, h)
        img = img.resize((max(21, int(w * ratio)), max(21, int(h * ratio))), Image.NEAREST)
        w, h = img.size
    px = img.load()
    # Global midpoint threshold works well for printed/screenshot/digital QR displays
    vals = [px[x, y] for y in range(0, h, max(1, h // 40)) for x in range(0, w, max(1, w // 40))]
    thresh = (min(vals) + max(vals)) // 2 if vals else 128
    bin_rows = [[1 if px[x, y] < thresh else 0 for x in range(w)] for y in range(h)]

    centers = []
    for y in range(0, h, max(1, h // 90)):
        for cx, mod in _find_finder_runs_1d(bin_rows[y]):
            col_line = [bin_rows[yy][int(round(cx))] for yy in range(h)]
            for cy, mod_y in _find_finder_runs_1d(col_line):
                if abs(cy - y) <= mod * 2.5 and abs(mod_y - mod) <= max(2.0, mod * 0.45):
                    if not any(abs(cx - px0) < mod * 3 and abs(cy - py0) < mod * 3 for px0, py0, _ in centers):
                        centers.append((cx, cy, (mod + mod_y) / 2.0))
    if len(centers) < 3:
        return ""

    # Identify top-left (closest to sum of distances to other two being small / right-angle vertex)
    centers = centers[:6]
    best_triple = None
    best_ortho = 1e9
    for i in range(len(centers)):
        for j in range(len(centers)):
            for k in range(len(centers)):
                if len({i, j, k}) < 3:
                    continue
                ax, ay, m0 = centers[i]
                bx, by, _ = centers[j]  # candidate top-right
                cx, cy, _ = centers[k]  # candidate bottom-left
                v1x, v1y = bx - ax, by - ay
                v2x, v2y = cx - ax, cy - ay
                n1 = (v1x * v1x + v1y * v1y) ** 0.5
                n2 = (v2x * v2x + v2y * v2y) ** 0.5
                if n1 < 10 or n2 < 10:
                    continue
                cos_ang = abs(v1x * v2x + v1y * v2y) / (n1 * n2)
                len_ratio = abs(n1 - n2) / max(n1, n2)
                # Ensure cross product > 0 (top-right clockwise from bottom-left relative to screen y-down)
                cross = v1x * v2y - v1y * v2x
                if cross > 0 and cos_ang + len_ratio < best_ortho:
                    best_ortho = cos_ang + len_ratio
                    best_triple = (centers[i], centers[j], centers[k])

    if not best_triple or best_ortho > 0.35:
        return ""
    (tlx, tly, m_tl), (trx, try_, m_tr), (blx, bly, m_bl) = best_triple
    avg_mod = (m_tl + m_tr + m_bl) / 3.0
    span_x = ((trx - tlx) ** 2 + (try_ - tly) ** 2) ** 0.5
    est_n = round(span_x / avg_mod) + 7
    n = min((21, 25, 29), key=lambda cand: abs(cand - est_n))
    ux, uy = (trx - tlx) / (n - 7), (try_ - tly) / (n - 7)
    vx, vy = (blx - tlx) / (n - 7), (bly - tly) / (n - 7)
    ox = tlx - 3.0 * ux - 3.0 * vx
    oy = tly - 3.0 * uy - 3.0 * vy

    grid = []
    for r in range(n):
        row = []
        for c in range(n):
            sx = int(round(ox + c * ux + r * vx))
            sy = int(round(oy + c * uy + r * vy))
            row.append(bin_rows[sy][sx] if 0 <= sx < w and 0 <= sy < h else 0)
        grid.append(row)
    return _decode_grid_matrix(grid)
