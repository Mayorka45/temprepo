"""
receipt_geometry.py

Geometry-based receipt parser. Instead of working on a flat list of text
lines, it uses the bounding boxes PaddleOCR returns:

  1. deskew       estimate the receipt tilt from box edges, rotate coordinates
  2. row grouping cluster boxes into rows by vertical overlap (not a fixed
                  y threshold), so "label ........ amount" lands in ONE row
  3. row typing   ignored (tax/payment/subtotal), item, total-candidate
  4. total        score every candidate (keyword, position, magnitude,
                  item-sum consistency, payment echo, fragment penalty)
  5. total check  sanity-check the chosen total against the payment line and
                  the item sum; detect "hidden characters" (creases, faded or
                  deleted ink) and, in deleted-ink mode, reconstruct the total
  6. merchant     the tallest-font row among the first few rows

This file is standalone: the regexes and keyword lists from your parser.py
are copied in below and it imports nothing from parser.py.

Usage with PaddleOCR (2.x or 3.x result objects both work):

    from receipt_geometry import parse_paddle_result
    result = ocr.ocr(img_path)            # or ocr.predict(img_path) on 3.x
    fields = parse_paddle_result(result)  # same keys as parse_receipt()

Or with your own boxes: items = [(poly_or_bbox, text, conf), ...]

    from receipt_geometry import parse_receipt_geometric
    fields = parse_receipt_geometric(items, debug=True)
    fields_ink = parse_receipt_geometric(items, guess_missing=True)  # deleted-ink mode

Output = the same keys as receipt_parser.parse_receipt (merchant, date,
total_amount, currency, total_line_raw, reconciliation) plus a "geometry"
block (skew, total score/margin, runner-up, total_check) and, with
debug=True, "rows".

geometry.total_check:
    status          "ok" | "suspect" | "reconstructed" | "missing"
    flags           human-readable warnings to show next to the total
    suggestion      what deleted-ink mode would use: {value, method, reason}
    reconstructed   set when the value on screen is NOT what the OCR read:
                    {from, to, method, reason}
    confidence      replaces the OCR box confidence when reconstructed
    source_indices  OCR boxes that supported the reconstruction (payment line)

Not handled: receipts photographed sideways (90 degrees), multi-column
layouts, two receipts in one image. Deskew only fixes small tilt.
"""

from __future__ import annotations

import datetime as _dt
import math
import re
import statistics
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Optional

# ----------------------------------------------------------------------------
# Standalone copies of the regexes / keyword lists from your parser.py.
# This module no longer imports parser.py at all, so it cannot silently
# fall back to it. Edit the lists here from now on.
# ----------------------------------------------------------------------------
DEFAULT_CURRENCY = "MAD"
TIME_PATTERN = re.compile(
    r"(?<![\d:.])([01]?\d|2[0-3])\s?[:hH]\s?([0-5]\d)(?::[0-5]\d)?(?:\s?([AaPp][Mm]))?(?![\d:])"
)
# "22:03:21" is hours:minutes:seconds. Looked for first, and allowed to touch a digit on the left, because OCR
# glues the date to it ("01-11-30:522:03:21"): with only the pattern above, the minutes:seconds "03:21" was read.
# also "14:33: 13", and "09:00:271gutb": one stray digit after the seconds is show-through from the back of thin paper
HMS_PATTERN = re.compile(r"([01]?\d|2[0-3])\s?:\s?([0-5]\d)\s?:\s?[0-5]\d(?!\d{2})")
# Moroccan phone numbers: 0 + 9 digits in five 2-digit groups with ONE separator ("05 24 44 33 77",
# "05.24.42.41.00"). Never a date, time or amount. Strict on purpose: prices like "30 00 60.00" must not match.
PHONE_PATTERN = re.compile(r"(?<![\d.,])0\d([ .\-])\d{2}\1\d{2}\1\d{2}\1\d{2}(?![\d.,])")
# A currency SYMBOL counts only when it is attached to a price with cents ("€ 2.00", "12.50$"): a lone or
# misread symbol ("$N° PATENTE", a stray "€" from noise) used to turn Moroccan receipts into USD / EUR.
_PRICE = r"\d+[.,]\d{2}"
CURRENCY_TOKENS = [
    (r"\bMAD\b", "MAD"),
    (r"\bDHS?\b", "MAD"),
    (rf"\bEUR\b|€\s?{_PRICE}|{_PRICE}\s?€", "EUR"),
    (rf"\bUSD\b|\$\s?{_PRICE}|{_PRICE}\s?\$", "USD"),
    (rf"\bGBP\b|£\s?{_PRICE}|{_PRICE}\s?£", "GBP"),
]

TOTAL_KEYWORDS = [
    "total ttc", "net a payer", "net à payer", "montant total",
    "grand total", "amount due", "total due", "total",
]

IGNORE_KEYWORDS = [
    "sous total", "sous-total", "subtotal", "tva", "tua", "vat", "remise", "discount",
    "especes", "espece", "espèces", "espèce", "comptant", "cash", "carte", "card",
    "monnaie", "rendu", "change", "reste a payer", "reste à payer",
    "version", "varsion", "etat", "capital",
]

# Payment / change words. "exact" must match a whole word; "fuzzy" words are
# long enough that an OCR typo (COPTANT, COUPTANT, ESPECS...) still counts.
from receipt_vocab import (CHANGE_EXACT, CHANGE_FUZZY, DOCUMENT_TITLE_WORDS, HEADER_NOISE, ID_DIGITS,  # noqa: E402
                           ID_WORDS, INFO_LINE_WORDS, PAYMENT_EXACT, PAYMENT_FUZZY, RECEIPT_NO_LABELS, TAX_WORDS, find_brand,
                           normalize)
FUZZY_RATIO = 0.85

TAX_SUMMARY_LABELS = {"ht", "tva", "tur", "ttc", "itc"}

RECEIPT_END_MARKERS = ("merci pour votre visite",)

LOW_CONFIDENCE_THRESHOLD = 0.70
AMOUNT_TOLERANCE = 0.05

DATE_PATTERN = re.compile(
    r"(\d{1,2}[/\-.]\d{1,2}[/\-.]\d{2,4}|\d{4}[/\-.]\d{1,2}[/\-.]\d{1,2})"
)
MONTH_NAMES = (
    r"JAN\.?|F[EÉ]V\.?|MARS?|AVR\.?|MAI|JUIN?|JUIL\.?|"
    r"AO[UÛ]T?|SEPT?\.?|OCT\.?|NOV\.?|D[EÉ]C\.?|"
    r"FEB\.?|APR\.?|MAY|JUN\.?|JUL\.?|AUG\.?"
)
TEXT_MONTH_DATE_PATTERN = re.compile(
    rf"\b(\d{{1,2}}\s+(?:{MONTH_NAMES})\s+\d{{2,4}})\b", re.IGNORECASE
)
# Same, when OCR cut the year at a box edge and the next box repeats it: "SAMEDI 13 JUIN 2 2026" (seen on a
# folded receipt). The stray fragment must be the start of the year that follows, so nothing else is swallowed.
SPLIT_YEAR_DATE_PATTERN = re.compile(
    rf"\b(\d{{1,2}})\s+({MONTH_NAMES})\s+(\d{{1,3}})\s+(\d{{4}})\b", re.IGNORECASE
)
# " ?" before the separator: OCR sometimes splits "9.00" into "9 .00" (seen on
# a folded receipt). normalize_amount() strips the space.
AMOUNT_PATTERN = re.compile(
    r"(?:\d+(?: \d{3})* ?[.,]\d{2}(?!\s*%)|\d+(?: \d{3})* ?[.,]\d[cC](?!\s*%))"
)


def normalize_amount(raw: str) -> Optional[float]:
    raw = raw.strip().replace(" ", "")
    if not raw:
        return None
    if "," in raw and "." in raw:
        if raw.rfind(",") > raw.rfind("."):
            raw = raw.replace(".", "").replace(",", ".")
        else:
            raw = raw.replace(",", "")
    elif "," in raw:
        if re.search(r",\d{2}$", raw):
            raw = raw.replace(",", ".")
        else:
            raw = raw.replace(",", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _amounts_on_line(line: str) -> list[float]:
    vals = []
    for raw in AMOUNT_PATTERN.findall(line):
        raw = raw.rstrip("cC")
        if raw.count(".") == 1 and len(raw.rsplit(".", 1)[1]) == 1:
            raw += "0"
        val = normalize_amount(raw)
        if val is not None and val > 0:
            vals.append(val)
    return vals


def _is_probable_total_fragment(candidate: float, total: float) -> bool:
    total_str, cand_str = f"{total:.2f}", f"{candidate:.2f}"
    return len(cand_str) < len(total_str) and total_str.endswith(cand_str)


def _dropped_digits(read: float, ref: float, max_drop: int = 2) -> bool:
    """True when `read` looks like `ref` with 1-2 integer digits hidden
    (leading OR inner): 9.00 vs 89.00, 9.00 vs 98.00, 5.50 vs 15.50.
    Decimals must be identical."""
    if ref <= read:
        return False
    ri, rd = f"{read:.2f}".split(".")
    fi, fd = f"{ref:.2f}".split(".")
    if rd != fd or not 1 <= len(fi) - len(ri) <= max_drop:
        return False
    it = iter(fi)
    return all(ch in it for ch in ri)  # ri is a subsequence of fi


def _fuzzy_hit(text: str, exact: tuple, fuzzy: tuple) -> bool:
    for tok in re.findall(r"[^\W\d_]+", text.lower()):
        if tok in exact or tok in fuzzy:
            return True
        if len(tok) >= 5:
            for w in fuzzy:
                if SequenceMatcher(None, tok, w).ratio() >= FUZZY_RATIO:
                    return True
    return False


def extract_currency(lines: list[str]) -> str:
    text = "\n".join(lines).upper()
    for pattern, code in CURRENCY_TOKENS:
        if re.search(pattern, text, re.IGNORECASE):
            return code
    return DEFAULT_CURRENCY
def _clock(m) -> str:
    h, mi = int(m.group(1)), m.group(2)
    ap = ((m.group(3) if m.re.groups >= 3 else None) or "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return f"{h:02d}:{mi}"
def _find_time(line: str):
    return HMS_PATTERN.search(line) or TIME_PATTERN.search(line)


def extract_time(lines: list[str]) -> Optional[str]:
    lines = [PHONE_PATTERN.sub(" ", line) for line in lines]
    # Pass 1: a line that also contains the date ("15-09-2024 14:32") is the likeliest place for the time.
    for line in lines:
        if DATE_PATTERN.search(line):
            t = _find_time(DATE_PATTERN.sub(" ", line))   # blank the date first
            if t:
                return _clock(t)
    # Pass 2: any other line, skipping opening-hours ranges like "09:00 - 22:00".
    for line in lines:
        if "-" in line and len(TIME_PATTERN.findall(line)) >= 2:
            continue
        t = _find_time(line)
        if t:
            return _clock(t)
    return None


def plausible_date(raw: str) -> bool:
    """A real calendar date, not a phone fragment or an OCR mix-up ('01-41-30' has month 41, '05.24.42' month 24).
    Not in the future either: a receipt is never from after next year ('01-11-30' would be 2030)."""
    a, b, c = (int(p) for p in re.split(r"[/\-.]", raw))
    if a > 999:                          # 2026-11-13
        y, m, d = a, b, c
    else:
        d, m, y = a, b, c
        if m > 12 and d <= 12:           # 12/31/2019
            d, m = m, d
    y += 2000 if y < 100 else 0
    return 1 <= d <= 31 and 1 <= m <= 12 and 2000 <= y <= _dt.date.today().year + 1


# "<label> [N°|#|:] <number>": the number must contain a digit; it may hold letters, "/" or "-" (010090/1).
_RECEIPT_NO_RE = re.compile(
    rf"(?<![a-z])({'|'.join(RECEIPT_NO_LABELS)})\.?\s*(?:n\s?[°o]\.?|#)?\s*[:#.]?\s*([a-z0-9][a-z0-9/\-]{{0,30}})",
    re.IGNORECASE)


def extract_receipt_no(lines: list[str]) -> Optional[str]:
    """The receipt's own number (ticket / invoice / note / order number): the transaction id printed on it.
    Labels are tried most specific first, so "Ticket : 422" beats "Num Pedido: 45". Registration and phone lines
    (ICE, RC, Patente, Tel...) are never used."""
    found = {}
    for line in lines:
        if INFO_LINE_RE.match(re.sub(r"\s+", "", line.lower())) or PHONE_PATTERN.search(line):
            continue
        for m in _RECEIPT_NO_RE.finditer(line):
            label, value = m.group(1).lower(), m.group(2).strip("-/")
            amount = re.match(r"[.,]\d", line[m.end():])                 # "Total Facture : 270.00": a price
            after_total = "total" in line[:m.start()].lower()
            if any(c.isdigit() for c in value) and not amount and not after_total and label not in found:
                found[label] = value
    for label in RECEIPT_NO_LABELS:
        if label in found:
            return found[label]
    return None


def extract_date(lines: list[str]) -> Optional[str]:
    for line in lines:
        for m in DATE_PATTERN.finditer(PHONE_PATTERN.sub(" ", line)):
            if plausible_date(m.group(1)):
                return m.group(1)
    for line in lines:
        m = TEXT_MONTH_DATE_PATTERN.search(line)
        if m:
            return m.group(1)
    for line in lines:
        m = SPLIT_YEAR_DATE_PATTERN.search(line)
        if m and m.group(4).startswith(m.group(3)):
            return f"{m.group(1)} {m.group(2)} {m.group(4)}"
    return None


# ----------------------------------------------------------------------------
# Tunables
# ----------------------------------------------------------------------------
MIN_DESKEW_DEG = 0.3          # ignore tilt below this
ROW_OVERLAP_MIN = 0.5         # fraction of the smaller box height that must overlap
COL_OVERLAP_MIN=0.5
SIDE_RECEIPT_MAX_SHARE = 0.4  # a separate band of text this small next to the receipt is a neighbouring receipt...
PRICE_COLUMN_MIN_SHARE = 0.6  # ...unless this share of its boxes are prices: then it is the receipt's price column
MERCHANT_SEARCH_ROWS = 6       # header lines considered for the merchant name
# Merchant = the header line with the best score.  Every line is scored on the same features:
MERCHANT_WEIGHTS = {
    "size": 2.0,        # font height / tallest header line (names are printed big)
    "position": 1.0,    # 1 for the first line, falling to 0 at the end of the window
    "letters": 0.5,     # share of letters among the characters (names are words, not numbers)
    "brand": 3.0,       # mentions a chain from receipt_vocab.BRANDS
    "noise": -3.0,      # tel / table / locator / order ... (receipt_vocab.HEADER_NOISE)
    "id": -3.0,         # ICE / IF / RC / PATENTE + number, or a long digit run
    "date": -3.0,
    "amount": -3.0,
    "title": -3.0,      # only document-title words: RECEIPT, TICKET DE CAISSE, DOCUMENT PROVISOIRE
}
MERCHANT_MIN_SCORE = 1.0        # best line below this -> no merchant (rather than a wrong one)
W_KEYWORD = 1.0               # multiplies the keyword weight (3 specific / 2 plain "total")
W_MAGNITUDE = 1.0
W_POSITION = 0.6
W_CONSISTENCY = 2.0           # candidate == sum of the other item rows
W_ECHO = 1.0                  # same value repeated on a payment/tax row
PREV_LINK_MAX_PITCH = 1.2     # TOTAL label may borrow the row above only if it is this close (row pitches)
MAX_DRIFT = 0.75            # max |label-to-amount| y offset (in row pitches) when re-pairing
COLUMN_TOL_H = 3.0            # price-column tolerance, in median box heights
COLUMN_TOL_W = 0.08           # ... or this fraction of the receipt width (whichever is larger)
W_FRAGMENT = -3.0             # candidate looks like a truncated copy of another candidate

REPAIRED_CONF_CAP = 0.80       # amounts rebuilt from '6500' / '30 00' are shown as 'check me'
CONF_TWO_SOURCES = 0.85       # reconstructed total backed by payment line AND item sum
CONF_ONE_SOURCE = 0.60        # backed by one of them
CONF_SUM_ONLY_MISSING = 0.45  # total absent, only the item sum (a lower bound)

_CURRENCY_RE = re.compile(r"\b(MAD|DHS?|EUR|USD|GBP)\b|[€$£]", re.IGNORECASE)
_LETTER_RE = re.compile(r"[^\W\d_]")  # any unicode letter (Latin, Arabic, ...)


# ----------------------------------------------------------------------------
# Data structures
# ----------------------------------------------------------------------------
@dataclass
class Box:
    text: str
    conf: float
    x0: float
    y0: float
    x1: float
    y1: float
    idx: int = -1  # position in the original OCR list (what the UI's `lines` uses)
    repaired: bool = False  # amount text was rebuilt (decimal point / space restored)

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2

    @property
    def cy(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return max(self.y1 - self.y0, 1e-6)


@dataclass
class Row:
    boxes: list[Box] = field(default_factory=list)
    # filled by classify()
    ignored: bool = False
    after_end: bool = False
    payment: bool = False
    change: bool = False
    kw: float = 0.0
    linked_kw: float = 0.0
    link_src: Optional["Row"] = None
    off_column: bool = False

    @property
    def y0(self) -> float:
        return statistics.mean(b.y0 for b in self.boxes)

    @property
    def y1(self) -> float:
        return statistics.mean(b.y1 for b in self.boxes)

    @property
    def y(self) -> float:
        return (self.y0 + self.y1) / 2

    @property
    def h(self) -> float:
        return max(b.h for b in self.boxes)

    @property
    def text(self) -> str:
        return " ".join(b.text for b in self.boxes)

    @property
    def amounts(self) -> list[float]:
        out: list[float] = []
        for b in self.boxes:
            out.extend(_amounts_on_line(b.text))
        return out

    def _best_amount(self) -> tuple[Optional[float], Optional[Box]]:
        """Highest amount in the row and the box holding it (right-most on ties).
        Receipts print  QTY  UNIT PRICE  TOTAL PRICE, so the highest amount is the
        line total (unit price <= total whenever qty >= 1)."""
        best_v, best_b = None, None
        for b in self.boxes:
            for v in _amounts_on_line(b.text):
                if best_v is None or v >= best_v:
                    best_v, best_b = v, b
        return best_v, best_b

    @property
    def amount_box(self) -> Optional[Box]:
        """Box holding the row's highest amount (the line total)."""
        return self._best_amount()[1]

    @property
    def value(self) -> Optional[float]:
        """Highest amount in the row (the line total)."""
        return self._best_amount()[0]

    @property
    def value_conf(self) -> float:
        b = self.amount_box
        if not b:
            return 0.0
        return min(b.conf, REPAIRED_CONF_CAP) if b.repaired else b.conf

    @property
    def label_idx(self) -> Optional[int]:
        """Original index of the left-most box that has letters (the item
        description). None when the row has no description at all."""
        for b in self.boxes:
            if _LETTER_RE.search(_CURRENCY_RE.sub("", b.text)):
                return b.idx
        return None

    @property
    def pure_numeric(self) -> bool:
        """Row with no letters once currency tokens are removed (e.g. '98.00 MAD')."""
        return not _LETTER_RE.search(_CURRENCY_RE.sub("", self.text))

    @property
    def eligible(self) -> bool:
        return not self.ignored and not self.after_end
@dataclass
class Col:
    boxes: list[Box] = field(default_factory=list)

    @property
    def x0(self) -> float:
        return min(b.x0 for b in self.boxes)

    @property
    def x1(self) -> float:
        return max(b.x1 for b in self.boxes)

    @property
    def cx(self) -> float:
        return (self.x0 + self.x1) / 2   

# ----------------------------------------------------------------------------
# Input handling
# ----------------------------------------------------------------------------
def _as_poly(p) -> list[list[float]]:
    """Accept a 4-point polygon or an [x0, y0, x1, y1] bbox; return 4 points."""
    if hasattr(p, "tolist"):
        p = p.tolist()
    if len(p) == 4 and not hasattr(p[0], "__len__"):
        x0, y0, x1, y1 = p
        return [[x0, y0], [x1, y0], [x1, y1], [x0, y1]]
    return [[float(x), float(y)] for x, y in p]


def paddle_result_to_items(result) -> list[tuple]:
    """Convert a PaddleOCR result (2.x list format or 3.x dict-like) to
    [(polygon, text, confidence), ...]."""
    if not result:
        return []
    page = result[0]
    if page is None:
        return []

    # PaddleOCR 3.x: dict-like result with rec_texts / rec_scores / rec_polys
    try:
        texts = page["rec_texts"]
        scores = page["rec_scores"]
        polys = page["rec_polys"] if "rec_polys" in page else page["dt_polys"]
        return [(_as_poly(p), str(t), float(s)) for p, t, s in zip(polys, texts, scores)]
    except (KeyError, TypeError, IndexError):
        pass

    # PaddleOCR 2.x: [[poly, (text, conf)], ...]
    items = []
    for entry in page:
        poly, (text, conf) = entry[0], entry[1]
        items.append((_as_poly(poly), str(text), float(conf)))
    return items


# ----------------------------------------------------------------------------
# 1. Deskew
# ----------------------------------------------------------------------------
def estimate_skew(polys: list[list[list[float]]]) -> float:
    """Median angle (radians) of the top edges of wide, horizontal-ish boxes."""
    angles = []
    for p in polys:
        dx, dy = p[1][0] - p[0][0], p[1][1] - p[0][1]
        width = math.hypot(dx, dy)
        height = math.hypot(p[3][0] - p[0][0], p[3][1] - p[0][1])
        if width > 1.5 * height and width > 0:
            angles.append(math.atan2(dy, dx))
    if not angles:
        return 0.0
    angle = statistics.median(angles)
    # Only small tilt is corrected; sideways receipts need a different fix.
    return angle if abs(angle) < math.radians(30) else 0.0


def rotate_polys(polys, angle: float):
    """Rotate all points by -angle around the centroid of the whole receipt."""
    pts = [pt for p in polys for pt in p]
    cx = statistics.mean(pt[0] for pt in pts)
    cy = statistics.mean(pt[1] for pt in pts)
    c, s = math.cos(angle), math.sin(angle)
    out = []
    for p in polys:
        out.append(
            [
                [cx + (x - cx) * c + (y - cy) * s, cy - (x - cx) * s + (y - cy) * c]
                for x, y in p
            ]
        )
    return out


def build_boxes(items: list[tuple]) -> tuple[list[Box], float]:
    # Keep the original index of every item; skip ones with no usable polygon
    # (e.g. the server sends box=[] when OCR returned no coordinates).
    valid = []
    for idx, it in enumerate(items):
        try:
            poly = _as_poly(it[0])
        except (TypeError, ValueError):
            continue
        if len(poly) == 4 and str(it[1]).strip():
            valid.append((idx, poly, str(it[1]).strip(), float(it[2])))
    if not valid:
        return [], 0.0

    polys = [v[1] for v in valid]
    angle = estimate_skew(polys)
    if abs(math.degrees(angle)) >= MIN_DESKEW_DEG:
        polys = rotate_polys(polys, angle)
    else:
        angle = 0.0
    boxes = []
    for (idx, _, text, conf), poly in zip(valid, polys):
        xs = [p[0] for p in poly]
        ys = [p[1] for p in poly]
        boxes.append(Box(text, conf, min(xs), min(ys), max(xs), max(ys), idx))
    return boxes, angle


_WORD_RE = re.compile(r"[^\W\d_]{3,}")


def drop_side_receipts(boxes: list[Box]) -> list[Box]:
    """Photos of a receipt lying among others catch the edge of the next one ("Saladi", "CAISSIER : Y", "21.00"
    down the side of the picture). Rows span the whole photo, so those words and prices joined this receipt's rows:
    a neighbour's "TOTAL" took this receipt's "21.00", a neighbour's "Taux TVA" hid "Total 51.00 dhs".

    The text is cut into vertical bands that no box bridges (a receipt's long lines, its address, its footer,
    hold its own columns together). The band with the most text is the receipt. Another band is dropped only when
    it is much smaller, holds a real word, AND is not mostly prices: a price column standing alone ("Total",
    "23.00", "264.50") belongs to this receipt."""
    if len(boxes) < 8:
        return boxes
    bands: list[list] = []                        # [x0, x1, boxes]
    for b in sorted(boxes, key=lambda b: b.x0):
        if bands and b.x0 <= bands[-1][1]:
            bands[-1][1] = max(bands[-1][1], b.x1)
            bands[-1][2].append(b)
        else:
            bands.append([b.x0, b.x1, [b]])
    if len(bands) < 2:
        return boxes
    weight = lambda band: sum(len(b.text) for b in band[2])
    main = max(bands, key=weight)
    keep: list[Box] = []
    for band in bands:
        has_word = any(_WORD_RE.search(_CURRENCY_RE.sub("", b.text)) for b in band[2])
        prices = sum(1 for b in band[2] if _amounts_on_line(b.text)) / len(band[2])
        if (band is main or weight(band) > SIDE_RECEIPT_MAX_SHARE * weight(main) or not has_word
                or prices >= PRICE_COLUMN_MIN_SHARE):
            keep.extend(band[2])
    return keep


# ----------------------------------------------------------------------------
# 2. Row grouping
# ----------------------------------------------------------------------------
def group_columns(boxes: list[Box]) -> list[Col]:
    cols: list[Col] = []
    for b in sorted(boxes, key=lambda b: b.cx):
        if cols:                
            c = cols[-1]
            overlap = min(b.x1, c.x1) - max(b.x0, c.x0)
            if overlap / max(min(b.h, c.h), 1e-6) >= COL_OVERLAP_MIN:
                c.boxes.append(b)
                continue
        cols.append(Col([b]))
    for c in cols:
        c.boxes.sort(key=lambda b: b.y0)
        return cols
def group_rows(boxes: list[Box]) -> list[Row]:
    rows: list[Row] = []
    for b in sorted(boxes, key=lambda b: b.cy):
        if rows:
            r = rows[-1]
            overlap = min(b.y1, r.y1) - max(b.y0, r.y0)
            if overlap / max(min(b.h, r.h), 1e-6) >= ROW_OVERLAP_MIN:
                r.boxes.append(b)
                continue
        rows.append(Row([b]))
    for r in rows:
        r.boxes.sort(key=lambda b: b.x0)
    return rows


def _has_letters(text: str) -> bool:
    return bool(_LETTER_RE.search(_CURRENCY_RE.sub("", text)))


def _row_pitch(rows: list[Row]) -> float:
    gaps = [b.y - a.y for a, b in zip(rows, rows[1:]) if b.y - a.y > 0]
    return statistics.median(gaps) if gaps else float("inf")


_ENDS_DIGIT_RE = re.compile(r"\d$")
_CENTS_ONLY_RE = re.compile(r"^[.,]\d{1,2}(?!\d)")


def join_split_amounts(rows: list[Row]) -> None:
    """OCR sometimes splits one price into touching boxes: 'TOTAL' | '9' | '.00'.
    Neither piece parses as an amount, so the row looks label-only. Join a box
    ending in a digit with the next box when that one starts with '.dd'/',dd'
    and the two touch (gap under half a box height)."""
    for r in rows:
        out: list[Box] = []
        for b in r.boxes:
            p = out[-1] if out else None
            if (p is not None and _ENDS_DIGIT_RE.search(p.text) and _CENTS_ONLY_RE.match(b.text)
                    and b.x0 - p.x1 <= 0.5 * max(p.h, b.h)):
                out[-1] = Box(p.text + b.text, min(p.conf, b.conf), min(p.x0, b.x0), min(p.y0, b.y0),
                              max(p.x1, b.x1), max(p.y1, b.y1), p.idx, p.repaired or b.repaired)
            else:
                out.append(b)
        r.boxes = out


_BARE_WITH_QTY_RE = re.compile(r"^(\d{3,6})((?:\s+\d{1,2})?)$")


def repair_total_neighbours(rows: list[Row]) -> None:
    """A TOTAL row read as a fragment ('9.00') next to a row holding the same
    price without its decimal point ('8900 2'): two partial reads of one
    number. Rebuild the bare one (89.00) only when the TOTAL read is a
    truncated copy of it, so phone/ID numbers are never touched. find_total's
    crease logic then attributes 89.00 to the TOTAL row and flags it."""
    pitch = _row_pitch(rows)
    for r in rows:
        if not (r.kw and r.value is not None):
            continue
        for o in rows:
            if o is r or not o.eligible or o.value is not None or abs(o.y - r.y) > 2 * pitch:
                continue
            for b in o.boxes:
                m = _BARE_WITH_QTY_RE.match(b.text.strip())
                if not m:
                    continue
                d = m.group(1)
                cand = float(f"{d[:-2]}.{d[-2:]}")
                if _is_probable_total_fragment(r.value, cand) or _dropped_digits(r.value, cand):
                    b.text = f"{d[:-2]}.{d[-2:]}{m.group(2)}"
                    b.repaired = True
                    break


def merge_drifted_columns(rows: list[Row]) -> list[Row]:
    """Photos of curved / tilted receipts often leave the price column half a
    row lower (or higher) than the descriptions, so a label and its amount end
    up in different rows. Re-pair lone amount rows with the closest label row,
    after estimating the column's systematic offset."""
    if len(rows) < 4:
        return rows
    labels = [r for r in rows if r.value is None and _has_letters(r.text)]
    orphans = [r for r in rows if r.value is not None and r.pure_numeric]
    if not labels or not orphans:
        return rows

    # row pitch from rows that are NOT lone amounts (those interleave with the
    # labels when the column has drifted and would halve the measured pitch)
    base = [r for r in rows if not (r.value is not None and r.pure_numeric)]
    gaps = [b.y - a.y for a, b in zip(base, base[1:]) if b.y - a.y > 0]
    if not gaps:
        return rows
    pitch = statistics.median(gaps)

    def right_of(o: Row, l: Row) -> bool:      # amount must sit to the right of the label
        return o.boxes[0].x0 >= l.boxes[-1].x0

    def match(offset: float, tol: float) -> list[tuple[int, int]]:
        cand = sorted(
            (abs(o.y - offset - l.y), i, j)
            for i, o in enumerate(orphans) for j, l in enumerate(labels)
            if abs(o.y - offset - l.y) <= tol and right_of(o, l)
        )
        used_o, used_l, out = set(), set(), []
        for _, i, j in cand:
            if i not in used_o and j not in used_l:
                used_o.add(i); used_l.add(j); out.append((i, j))
        return out

    # estimate the column's vertical offset: the shift that pairs the most rows tightly
    best_off, best_n = 0.0, -1
    steps = [k * 0.05 * pitch for k in range(-15, 16)]
    steps.sort(key=abs)  # prefer small offsets on ties
    for off in steps:
        n = len(match(off, 0.25 * pitch))
        if n > best_n:
            best_off, best_n = off, n

    tol = 0.4 * pitch if best_n >= 2 else MAX_DRIFT * pitch
    pairs = match(best_off, tol)
    drop = set()
    for i, j in pairs:
        o, l = orphans[i], labels[j]
        l.boxes.extend(o.boxes)
        l.boxes.sort(key=lambda b: b.x0)
        drop.add(id(o))
    return [r for r in rows if id(r) not in drop]


_BARE_DIGITS_RE = re.compile(r"^\d{3,6}$")
_SPACE_CENTS_RE = re.compile(r"^(\d{1,5}) (\d{2})$")
_EMBEDDED_SPACE_CENTS_RE = re.compile(r"(?<![\d/.:\-])(\d{1,5}) (\d{2})(?![\d/.:\-]|\s*\d)")


def repair_decimal_less(rows: list[Row]) -> None:
    """OCR often drops the decimal point of a printed price: '65.00' comes out
    as '6500' or '30 00'. Those rows then look like they have no amount and the
    item is silently skipped. Rebuild them, but only where it is safe:

      '30 00'          (digits, space, two digits)  -> 30.00
      '6500'           (bare 3-6 digit number)      -> 65.00, only when it sits in
                       the same right-aligned price column as the normal amounts
      '290 00 / ESPECE' on a payment row            -> 290.00

    Repaired boxes are marked so their confidence is capped and the UI asks the
    user to check them."""
    strict = [r.amount_box for r in rows if r.eligible and r.value is not None]
    col = statistics.median(b.x1 for b in strict) if len(strict) >= 2 else None
    all_boxes = [b for r in rows for b in r.boxes]
    width = max(b.x1 for b in all_boxes) - min(b.x0 for b in all_boxes)
    med_h = statistics.median(b.h for b in all_boxes)
    tol = max(COLUMN_TOL_H * med_h, COLUMN_TOL_W * width)

    for r in rows:
        if r.after_end:
            continue
        if r.payment and r.value is None:
            for b in r.boxes:
                m = _EMBEDDED_SPACE_CENTS_RE.search(b.text)
                if m:
                    b.text = f"{b.text[:m.start()]}{m.group(1)}.{m.group(2)}{b.text[m.end():]}"
                    b.repaired = True
                    break
            continue
        if r.ignored or not _has_letters(r.text):
            continue
        # the right-most purely numeric box is the candidate (price column)
        numeric = [b for b in r.boxes if not _has_letters(b.text) and not _amounts_on_line(b.text)]
        if not numeric:
            continue
        b = max(numeric, key=lambda b: b.x1)
        cur = r.amount_box
        if cur is not None and cur.x1 >= b.x1:
            continue                      # the row already has an amount further right
        text = b.text.strip()
        m = _SPACE_CENTS_RE.match(text)
        if m:
            b.text = f"{m.group(1)}.{m.group(2)}"
            b.repaired = True
        elif _BARE_DIGITS_RE.match(text) and col is not None and abs(b.x1 - col) <= tol:
            b.text = f"{text[:-2]}.{text[-2:]}"
            b.repaired = True


def mark_price_column(rows: list[Row]) -> None:
    """Item prices are right-aligned in one column. Amounts whose right edge is
    far from that column (stray numbers in headers/footers) are not line items."""
    cand = [r for r in rows
            if r.eligible and r.value is not None and r.kw == 0 and r.linked_kw == 0
            and _has_letters(r.text)]
    if len(cand) < 3:
        return
    col = statistics.median(r.amount_box.x1 for r in cand)
    all_boxes = [b for r in rows for b in r.boxes]
    width = max(b.x1 for b in all_boxes) - min(b.x0 for b in all_boxes)
    med_h = statistics.median(b.h for b in all_boxes)
    tol = max(COLUMN_TOL_H * med_h, COLUMN_TOL_W * width)
    for r in rows:
        if r.eligible and r.value is not None and r.kw == 0 and r.linked_kw == 0:
            r.off_column = abs(r.amount_box.x1 - col) > tol


# ----------------------------------------------------------------------------
# 3. Row typing
# ----------------------------------------------------------------------------
def _keyword_weight(low: str) -> float:
    for kw in TOTAL_KEYWORDS:
        if kw in low:
            return 2.0 if kw == "total" else 3.0
    return 0.0


# "Tel. : 05...", "Table : 136" and "Tab le : 1.36" (OCR split the word); "TABLETTE CHOCOLAT" is still an item.
INFO_LINE_RE = re.compile(rf"^(?:{'|'.join(INFO_LINE_WORDS)})(?![a-z])")


def classify_rows(rows: list[Row]) -> None:
    end_idx = len(rows)
    for i, r in enumerate(rows):
        if any(m in r.text.lower() for m in RECEIPT_END_MARKERS):
            end_idx = i
            break

    in_block = False
    for i, r in enumerate(rows):
        low = r.text.lower().strip()
        r.after_end = i >= end_idx
        r.payment = _fuzzy_hit(low, PAYMENT_EXACT, PAYMENT_FUZZY)
        r.change = _fuzzy_hit(low, CHANGE_EXACT, CHANGE_FUZZY)
        # "Total (incl VAT)", "Total TTC (TVA incluse)": the grand total, tax included -> not a tax line
        tax_included_total = (_keyword_weight(low) > 0 and any(w in low for w in ("incl", "ttc", "inclus"))
                              and not any(w in low for w in ("sous", "sub")))
        words = re.findall(r"[^\W\d_]+", low)
        if INFO_LINE_RE.match(re.sub(r"\s+", "", low)) or PHONE_PATTERN.search(r.text):
            r.ignored = True          # "Tel. : 05.24.42.41.00", "Table : 136": information, not a purchase
            in_block = False
            continue
        taxed = any(w in TAX_WORDS for w in words) and not tax_included_total
        if (low in TAX_SUMMARY_LABELS or (any(ig in low for ig in IGNORE_KEYWORDS) and not tax_included_total)
                or taxed or r.payment or r.change):
            r.ignored = True
            in_block = True
        elif in_block and r.pure_numeric and r.amounts:
            # numbers printed under a tax/payment label (HT/TVA/TTC breakdown)
            r.ignored = True
        else:
            in_block = False

    # "COMPTANT" printed alone with its amount in the next row
    for i, r in enumerate(rows[:-1]):
        nxt = rows[i + 1]
        if (r.payment or r.change) and not r.amounts and nxt.pure_numeric and nxt.amounts:
            nxt.payment = nxt.payment or r.payment
            nxt.change = nxt.change or r.change

    for r in rows:
        r.kw = _keyword_weight(r.text.lower()) if r.eligible else 0.0

    # Label printed alone ("TOTAL") with its value in a neighbouring row.
    pitch = _row_pitch(rows)
    for i, r in enumerate(rows):
        if not (r.kw and not r.amounts):
            continue
        linked = False
        for j in (i + 1, i + 2):
            if j < len(rows) and rows[j].eligible and rows[j].pure_numeric and rows[j].amounts:
                rows[j].linked_kw = max(rows[j].linked_kw, r.kw * 0.9)
                rows[j].link_src = r
                linked = True
                break
        if not linked and i > 0:
            # backward link only to a row right above; a number further away is
            # left alone so the total is reported missing instead of borrowed
            p = rows[i - 1]
            if (p.eligible and p.pure_numeric and p.amounts
                    and abs(p.y - r.y) <= PREV_LINK_MAX_PITCH * pitch):
                p.linked_kw = max(p.linked_kw, r.kw * 0.7)
                p.link_src = r


def item_rows(rows: list[Row], total_row: Optional[Row] = None) -> list[Row]:
    """Rows that are purchases.  With total_row (a labelled TOTAL), nothing printed below it counts:
    payment, change and tax lines come there ("EUR 2.00", "Cambio 1.00", "IVA ... 0.91")."""
    below = total_row.y if total_row is not None and (total_row.kw or total_row.linked_kw) else None
    return [
        r for r in rows
        if r.eligible and r.value is not None and r.kw == 0 and r.linked_kw == 0
        and not r.off_column and not (below is not None and r.y > below)
    ]


# ----------------------------------------------------------------------------
# 4. Total detection
# ----------------------------------------------------------------------------
@dataclass
class Candidate:
    row: Row
    value: float
    score: float = 0.0
    parts: dict = field(default_factory=dict)


def find_total(rows: list[Row]) -> tuple[Optional[Candidate], Optional[Candidate]]:
    cands = [Candidate(r, r.value) for r in rows if r.eligible and r.value is not None]
    if not cands:
        return None, None

    items = item_rows(rows)
    max_val = max(c.value for c in cands)
    y_min, y_max = rows[0].y, rows[-1].y
    span = max(y_max - y_min, 1e-6)

    for c in cands:
        kw = max(c.row.kw, c.row.linked_kw) * W_KEYWORD
        mag = W_MAGNITUDE * (c.value / max_val)
        pos = W_POSITION * ((c.row.y - y_min) / span)

        others = [
            r.value for r in items
            if r is not c.row and not _is_probable_total_fragment(r.value, c.value)
        ]
        cons = W_CONSISTENCY if others and abs(sum(others) - c.value) <= AMOUNT_TOLERANCE else 0.0

        echo = W_ECHO if any(
            r is not c.row and r.ignored and not r.after_end
            and any(abs(a - c.value) < 0.005 for a in r.amounts)
            for r in rows
        ) else 0.0

        frag = W_FRAGMENT if any(
            o is not c and _is_probable_total_fragment(c.value, o.value) for o in cands
        ) else 0.0

        c.parts = {"keyword": kw, "magnitude": mag, "position": pos,
                   "consistency": cons, "echo": echo, "fragment": frag}
        c.score = kw + mag + pos + cons + echo + frag

    cands.sort(key=lambda c: c.score, reverse=True)
    best = cands[0]
    rest = cands[1:]

    # Crease case: the TOTAL row was read as a truncated fragment ("9.00") while
    # the full value ("89.00") was read elsewhere. The value is right, but it
    # belongs to the TOTAL row, so re-attribute it there (the old row then
    # counts as a normal line item in the reconciliation).
    if best.row.kw == 0 and best.row.linked_kw == 0:
        for c in rest:
            if max(c.row.kw, c.row.linked_kw) > 0 and _is_probable_total_fragment(c.value, best.value):
                best = Candidate(c.row, best.value, best.score,
                                 {**best.parts, "repaired_from": c.value})
                rest = [o for o in rest if o is not c]
                break

    return best, (rest[0] if rest else None)


# ----------------------------------------------------------------------------
# 5. Total sanity check + "deleted ink" reconstruction
# ----------------------------------------------------------------------------
_RANK = {"ok": 0, "suspect": 1, "reconstructed": 2, "missing": 3}


def _fmt(v: float) -> str:
    return f"{v:.2f}"


# trailing digits/separators on a label row: "TOTAL 9 .00" -> "9 .00", "TOTAL 9" -> "9"
_TRAILING_DIGITS_RE = re.compile(r"(?:^|\s)([\d.,][\d\s.,]*)$")


def _damaged_digits(row: Row, before_x: Optional[float] = None) -> Optional[str]:
    """Digit fragment at the end of a box of the TOTAL label row that did NOT
    parse as an amount ('TOTAL 9', '.00', '9 .0'): the row's own number is
    there but unreadable. Boxes holding a real amount are skipped, so this also
    catches a value glued on by merge_drifted_columns ('TOTAL 9' + '89.00').
    before_x: only look left of this x (stray digits after the amount, like
    '270.00 Dhs 6', are noise, not a damaged total)."""
    for b in row.boxes:
        if _amounts_on_line(b.text) or (before_x is not None and b.x0 >= before_x):
            continue
        m = _TRAILING_DIGITS_RE.search(_CURRENCY_RE.sub("", b.text).strip())
        if m and any(ch.isdigit() for ch in m.group(1)):
            return m.group(1).strip()
    return None


def analyze_total(rows: list[Row], best: Optional[Candidate], guess: bool,
                  pre_flags: tuple = ()) -> tuple[Optional[float], dict]:
    """Cross-check the chosen total against independent evidence:

      payment line  COMPTANT / ESPECES / CARTE amount (skipped when change is
                    given: the customer may have paid more than the total)
      item sum      sum of the line items

    Normal mode only reports (flags + suggestion). With guess=True ("deleted
    ink" mode) it also replaces the total when the evidence says characters
    are hidden. Returns (new_total_or_None, check)."""
    tol = AMOUNT_TOLERANCE
    flags = list(pre_flags)
    check = {"status": "ok", "mode": "deleted_ink" if guess else "normal",
             "flags": flags, "suggestion": None, "reconstructed": None,
             "confidence": None, "trusted": False, "source_indices": [],
             "demote_best": False}

    def bump(status: str) -> None:
        if _RANK[status] > _RANK[check["status"]]:
            check["status"] = status

    read = best.value if best else None
    repaired_from = best.parts.get("repaired_from") if best else None
    damaged = None
    if best is not None:
        label = best.row.link_src or best.row
        if label.kw:
            edge = None if best.row.link_src else best.row.amount_box.x0
            damaged = _damaged_digits(label, edge)
    unlabelled = best is not None and best.row.kw == 0 and best.row.linked_kw == 0

    pays = [r for r in rows if r.payment and r.value is not None and not r.after_end]
    has_change = any(r.change and not r.after_end for r in rows)
    pay_val = round(sum(r.value for r in pays), 2) if pays and not has_change else None
    pay_ok = read is not None and pay_val is not None and abs(read - pay_val) <= tol
    check["trusted"] = pay_ok

    all_items = item_rows(rows, best.row if best else None)
    decide_missing = read is None or (unlabelled and not pay_ok)
    if decide_missing:
        vals = [r.value for r in all_items]            # the "total" may really be an item
    else:
        vals = [r.value for r in all_items
                if r is not best.row and not _is_probable_total_fragment(r.value, read)]
    isum = round(sum(vals), 2) if vals else None

    # candidate values and which evidence backs each one
    cands: list[tuple[float, list[str]]] = []
    if pay_val is not None and isum is not None and abs(pay_val - isum) <= tol:
        cands = [(pay_val, ["payment line", "item sum"])]
    else:
        if pay_val is not None:
            cands.append((pay_val, ["payment line"]))
        if isum is not None:
            cands.append((isum, ["item sum"]))
    mx = max(vals) if vals else 0.0
    usable = [c for c in cands if c[0] + tol >= mx]     # a total can't be below an item

    def pick(cs):
        return max(cs, key=lambda c: (len(c[1]), "payment line" in c[1]))

    verdict = None
    if decide_missing:
        if read is None:
            bump("missing")
            flags.append("The total amount isn't readable on this receipt.")
        else:
            bump("suspect")
            flags.append(f"No TOTAL label next to {_fmt(read)}; it was picked by size and position.")
        if usable:
            verdict = (*pick(usable), "missing" if read is None else "unlabelled")
    else:
        confirmed = any(abs(read - v) <= tol for v, _ in cands)
        disagree = [c for c in usable if abs(read - c[0]) > tol]
        dd = [c for c in disagree if _dropped_digits(read, c[0])]
        if dd:
            verdict = (*pick(dd), "digits hidden")
        elif cands and not confirmed:
            two = [c for c in usable if len(c[1]) >= 2]
            if two:
                verdict = (*two[0], "two sources agree")
            else:
                bump("suspect")
                what = ", ".join(f"{' + '.join(m)} {_fmt(v)}" for v, m in cands)
                flags.append(f"Total {_fmt(read)} doesn't match {what}.")
        if vals and read + tol < mx:
            bump("suspect")
            flags.append(f"Total {_fmt(read)} is smaller than a line item ({_fmt(mx)}).")
        conf = best.row.amount_box.conf if best.row.amount_box else None
        if conf is not None and conf < LOW_CONFIDENCE_THRESHOLD:
            bump("suspect")
            flags.append(f"Low OCR confidence on the total ({round(conf * 100)}%).")
        if repaired_from is not None:
            bump("reconstructed")
            check["reconstructed"] = {"from": repaired_from, "to": read,
                                      "method": "another amount on the receipt",
                                      "reason": "digits hidden"}
            # only the payment line is independent here: the "item sum" usually
            # contains the very row the value was taken from
            check["confidence"] = CONF_TWO_SOURCES if pay_ok else CONF_ONE_SOURCE
            flags.append(f"The TOTAL row read {_fmt(repaired_from)} (a digit looks hidden); "
                         f"{_fmt(read)} was taken from another amount on the receipt. "
                         "Check it against the receipt.")
            if pay_val is not None and not pay_ok:
                flags.append(f"The payment line reads {_fmt(pay_val)}, which doesn't match.")
        elif damaged is not None:
            # The TOTAL row has its own (unreadable) number, so the value linked
            # or glued from a neighbouring row is borrowed, not read. Never 'ok'.
            bump("reconstructed")
            check["reconstructed"] = {"from": None, "to": read, "method": "adjacent row",
                                      "reason": "digits hidden", "damaged_text": damaged}
            check["confidence"] = CONF_TWO_SOURCES if confirmed else CONF_ONE_SOURCE
            flags.append(f"TOTAL row read '{damaged}'; value taken from the adjacent row. "
                         "Check it against the receipt.")

    applied = None
    if verdict:
        v, methods, reason = verdict
        src = " + ".join(methods)
        check["suggestion"] = {"value": v, "method": src, "reason": reason}
        if not guess:
            bump("missing" if read is None else "suspect")
            flags.append(f"Possible hidden characters. Turn on 'Deleted ink?' to try {_fmt(v)} (from {src}).")
        else:
            applied = v
            check["status"] = "reconstructed"
            check["reconstructed"] = {"from": read, "to": v, "method": src, "reason": reason}
            check["confidence"] = (CONF_TWO_SOURCES if len(methods) >= 2
                                   else CONF_SUM_ONLY_MISSING if (methods == ["item sum"] and read is None)
                                   else CONF_ONE_SOURCE)
            check["demote_best"] = reason == "unlabelled"
            if "payment line" in methods:
                check["source_indices"] = sorted({b.idx for r in pays for b in r.boxes})
            if reason == "missing":
                msg = (f"No total on the receipt; guessed {_fmt(v)} from {src}. "
                       "Some characters may be missing.")
            elif reason == "unlabelled":
                msg = (f"No TOTAL label found; using {_fmt(v)} from {src} instead of {_fmt(read)}. "
                       "Some characters may be missing.")
            elif reason == "digits hidden":
                msg = (f"TOTAL read as {_fmt(read)} (digits look hidden by ink loss or a fold); "
                       f"corrected to {_fmt(v)} from {src}. Check it against the receipt.")
            else:
                msg = f"TOTAL read as {_fmt(read)} but {src} agree on {_fmt(v)}; using {_fmt(v)}."
            flags[:] = [f for f in flags if "isn't readable on this receipt" not in f
                        and "A TOTAL label was found" not in f] + [msg]
            if methods == ["item sum"] and read is None:
                flags.append("The item sum is only a lower bound if some items are unreadable.")
    return applied, check


# ----------------------------------------------------------------------------
# 6. Reconciliation (same keys as receipt_parser.reconcile_amounts)
# ----------------------------------------------------------------------------
_NUMBERS_ONLY_RE = re.compile(r"^[\d\s.,:x×*@=\-−]+$")


def item_label(row: Row) -> str:
    """The item's description: every box of the row except the price and pure numbers (quantity, unit price).
    A fold or tilt can split one name over two boxes ("CAFE" + "E CREME"); joining the row keeps all of it."""
    words = [b.text.strip() for b in sorted(row.boxes, key=lambda b: b.x0)
             if b is not row.amount_box and not _NUMBERS_ONLY_RE.match(b.text.strip())]
    return " ".join(w for w in words if w) or row.text


def reconcile(rows: list[Row], best: Optional[Candidate], guess: bool = False,
              trusted: bool = False) -> dict:
    result = {
        "line_items_sum": None, "line_items": [], "total_matches_sum": None,
        "total_estimated": False, "total_confidence": None, "guessed_item": None,
    }
    total_val = best.value if best else None
    items = [
        r for r in item_rows(rows, best.row if best else None)
        if not (best and r is best.row)
        and not (total_val is not None and _is_probable_total_fragment(r.value, total_val))
    ]
    if not items:
        return result

    computed = round(sum(r.value for r in items), 2)
    result["line_items_sum"] = computed
    result["line_items"] = [
        {"line_index": r.amount_box.idx, "label_index": r.label_idx,
         "line": r.text, "label": item_label(r), "amount": r.value, "confidence": r.value_conf,
         "repaired": bool(r.amount_box and r.amount_box.repaired)} for r in items
    ]

    total_conf = best.row.amount_box.conf if best and best.row.amount_box else None
    result["total_confidence"] = total_conf
    confident = [r for r in items if r.value_conf >= LOW_CONFIDENCE_THRESHOLD]
    low = [r for r in items if r.value_conf < LOW_CONFIDENCE_THRESHOLD]
    total_low = total_val is None or (total_conf is not None and total_conf < LOW_CONFIDENCE_THRESHOLD)

    if total_low and computed:
        result["total_estimated"] = True
        result["_estimated_total_value"] = computed
    elif total_val is not None:
        result["total_matches_sum"] = abs(total_val - computed) <= AMOUNT_TOLERANCE
        if len(low) == 1 and confident:
            guess_amt = round(total_val - sum(r.value for r in confident), 2)
            if guess_amt > 0:
                result["guessed_item"] = {"line": low[0].text, "guessed_amount": guess_amt}
        elif guess and trusted and not result["total_matches_sum"]:
            # total is backed by the payment line but items fall short: one
            # item may have lost a digit (e.g. 9.00 that should be 29.00)
            diff = round(total_val - computed, 2)
            if diff > 0:
                result["missing_amount"] = diff
                for r in items:
                    needed = round(r.value + diff, 2)
                    if _dropped_digits(r.value, needed):
                        result["guessed_item"] = {"line": r.text, "guessed_amount": needed,
                                                  "method": "hidden digit"}
                        break
    return result


# ----------------------------------------------------------------------------
# 7. Merchant
# ----------------------------------------------------------------------------
def _merchant_features(text: str, row: Row, idx: int, n: int, max_h: float) -> dict:
    toks = normalize(text).split()
    letters = sum(c.isalpha() for c in text)
    chars = max(sum(not c.isspace() for c in text), 1)
    words = re.findall(r"[^\W\d_]+", text.lower())
    is_id = (any(t in ID_WORDS and k + 1 < len(toks) and toks[k + 1][:1].isdigit() for k, t in enumerate(toks))
             or re.search(r"\d{%d,}" % ID_DIGITS, text) is not None)
    return {
        "size": row.h / max_h,
        "position": 1 - idx / n,
        "letters": letters / chars,
        "brand": 1.0 if find_brand(text) else 0.0,
        "noise": 1.0 if any(t in HEADER_NOISE for t in toks) else 0.0,
        "id": 1.0 if is_id else 0.0,
        "date": 1.0 if DATE_PATTERN.search(text) else 0.0,
        "amount": 1.0 if row.amounts else 0.0,
        "title": 1.0 if words and all(w in DOCUMENT_TITLE_WORDS for w in words) else 0.0,
    }


def merchant_candidates(rows: list[Row]) -> list[dict]:
    """Every header line with its features and score, best first."""
    header = [(i, r) for i, r in enumerate(rows[:MERCHANT_SEARCH_ROWS]) if len(_LETTER_RE.findall(r.text)) >= 2]
    if not header:
        return []
    max_h = max(r.h for _, r in header)
    out = []
    for i, r in header:
        text = r.text.strip()
        f = _merchant_features(text, r, i, MERCHANT_SEARCH_ROWS, max_h)
        out.append({"text": text, "score": round(sum(MERCHANT_WEIGHTS[k] * v for k, v in f.items()), 2),
                    "features": {k: round(v, 2) for k, v in f.items() if v}})
    return sorted(out, key=lambda c: -c["score"])


def find_merchant(rows: list[Row]) -> Optional[str]:
    """The best-scoring header line.  If it names a known chain after other words ("festaurant McDonald's"),
    the chain's clean name is returned; a line that starts with the chain ("MARJANE MARKET") is kept whole."""
    cands = merchant_candidates(rows)
    if not cands or cands[0]["score"] < MERCHANT_MIN_SCORE:
        return None
    text = cands[0]["text"]
    brand = find_brand(text)
    return brand[0] if brand and brand[2] > 0 else text


# ----------------------------------------------------------------------------
# Public API
# ----------------------------------------------------------------------------
# ----------------------------------------------------------------------------
# ONCF train tickets: a fixed layout, not a shop receipt
# ----------------------------------------------------------------------------
# Old layout: "Prix 370,00 Dh" (cents), "Départ : 10/08/2014 11:45", the sale line "... 21:42:12 07/08/2014 AEROPORT".
# New layout: travel date alone at the top ("28/10/2026"), "Prix 45 (Dh)" or "35 Dh" (no cents), the sale line
# "GARE DE CASA VOYAGEURS 19/10/2026 09:26:53", "N° 0970102740365261971". Both print the call-centre rate
# "Prix : 2,88 DH TTC/MN", a price per minute that must never be taken for the ticket price.
# Phone photos misread the printed words ("Volture", "Clesse", "Plece", "(Db)"), so they are matched loosely.
_ONCF_WORDS = ("classe", "voiture", "place", "depart", "dossier", "voyage", "grand", "public", "flex", "train",
               "gare", "voyageurs", "compart", "changement", "contremarque")
_ONCF_RATE_RE = re.compile(r"/\s*mn|ttc\s*/|centre\s*d.?appel|ketary|appel", re.IGNORECASE)
_ONCF_ANCHOR_RE = re.compile(r"\bprix\b|\bdhs?\b|\(dh\)|درهم|الثمن", re.IGNORECASE)
_ONCF_NUMBER_RE = re.compile(r"(?<![\d.,/:°])(\d{1,5}(?:[.,]\d{1,2})?)(?![\d.,/:])")
# "N° 0970102740365261971", "N 0900318...", or the 19 digits alone when a faded photo lost the "N°"
_ONCF_TICKET_NO_RE = re.compile(r"\bN\s*[°ºo]?\s*:?\s*(\d{15,22})\b|(?<![\d.,])(0\d{18})(?![\d.,])")
_ONCF_LONE_NUMBER_RE = re.compile(r"^\(?(\d{1,4}(?:[.,]\d{2})?)\)?\s?[a-z]{0,2}$", re.IGNORECASE)   # "45", "(45)", "45m"
_SECONDS_TIME_RE = re.compile(r"\d{1,2}:\d{2}:\d{2}")
_CLOCK_RE = re.compile(r"(?<![\d:])(\d{2}):(\d{2})(?![\d:])")         # tickets print "09:37": "1:28" is half-read
ONCF_MAX_PRICE = 20000.0        # MAD; anything above is a ticket or file number, not a fare
ONCF_GUESS_CONF = 0.6           # price taken from its place on the ticket, no label read: the review screen asks


_ONCF_DISTINCT = {"classe", "voiture", "dossier", "compart", "changement", "contremarque", "depart"}


def _one_edit(a: str, b: str) -> bool:
    """a and b differ by at most one letter (replaced, added or dropped): "volture"/"voiture", "plece"/"place",
    but not "votre"/"voiture" or "comptant"/"compart"."""
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    s, l = (a, b) if len(a) < len(b) else (b, a)
    return any(l[:i] + l[i + 1:] == s for i in range(len(l)))


def is_oncf_ticket(texts: list[str]) -> bool:
    """ONCF ticket: "ONCF" read plus 2 ticket words, or 4 ticket words of which 2 only a ticket prints ("Classe",
    "Voiture", "Dossier voyage"...). "Sur place", "Grand total", "Brasserie de la Gare" alone never qualify."""
    low = " ".join(texts).lower()
    tokens = set(re.findall(r"[^\W\d_]{4,}", low))
    found = {w for w in _ONCF_WORDS
             if w in low or (len(w) >= 5 and any(_one_edit(w, t) for t in tokens))}
    distinct = len(found & _ONCF_DISTINCT) + (2 if _ONCF_TICKET_NO_RE.search(" ".join(texts)) else 0)
    return ("oncf" in low and len(found) >= 2) or (distinct >= 2 and len(found) + distinct >= 4)


def read_oncf_ticket(rows: list[Row]) -> dict:
    """Price, travel date and ticket number of an ONCF ticket.
    Price: the largest number printed in or right beside a "Prix" / "Dh" / "درهم" label, rate lines excluded.
    Date: the travel date; the sale timestamp (a date next to hh:mm:ss) only when nothing else is printed."""
    boxes = [b for r in rows for b in r.boxes]
    anchors = [b for b in boxes if _ONCF_ANCHOR_RE.search(b.text) and not _ONCF_RATE_RE.search(b.text)]
    price, price_box = None, None
    for a in anchors:
        near = [b for b in boxes
                if abs(b.cy - a.cy) <= 1.5 * max(a.h, b.h) and min(abs(b.x0 - a.x1), abs(a.x0 - b.x1), 0 if (b.x0 <= a.x1 and a.x0 <= b.x1) else 1e9) <= 4 * a.h]
        for b in near:
            if _ONCF_RATE_RE.search(b.text) or PHONE_PATTERN.search(b.text) or DATE_PATTERN.search(b.text):
                continue
            if b is not a and _WORD_RE.search(_CURRENCY_RE.sub("", b.text)):
                continue                                   # "Adultes 2", "Voiture 22": counts, not prices
            for m in _ONCF_NUMBER_RE.finditer(b.text):
                v = normalize_amount(m.group(1))
                if v and 0 < v <= ONCF_MAX_PRICE and (price is None or v > price):
                    price, price_box = v, b
    guessed = False
    if price is None and boxes:
        # no "Prix" / "Dh" label read: the fare is the lone number in the ticket's lower right (seat, coach and
        # class numbers sit at the top, the train number on the left)
        x0, x1 = min(b.x0 for b in boxes), max(b.x1 for b in boxes)
        y0, y1 = min(b.y0 for b in boxes), max(b.y1 for b in boxes)
        for b in boxes:
            m = _ONCF_LONE_NUMBER_RE.match(b.text.strip())
            if m and b.cx >= x0 + 0.6 * (x1 - x0) and y0 + 0.4 * (y1 - y0) <= b.cy <= y0 + 0.85 * (y1 - y0):
                v = normalize_amount(m.group(1))
                if v and 1 <= v <= ONCF_MAX_PRICE and (price is None or v > price):
                    price, price_box, guessed = v, b, True
    travel, sale = None, None
    for r in rows:
        for m in DATE_PATTERN.finditer(PHONE_PATTERN.sub(" ", r.text)):
            if not plausible_date(m.group(1)):
                continue
            if _SECONDS_TIME_RE.search(r.text):
                sale = sale or m.group(1)
            else:
                travel = travel or m.group(1)
    date = travel or sale
    if date:
        date = re.sub(r"[.\-]", "/", date)                        # "28.10/2026" -> "28/10/2026"
    # departure = the first clock time on the ticket that is not the sale timestamp (hh:mm:ss)
    depart = next((f"{int(m.group(1)):02d}:{m.group(2)}" for r in rows if not _SECONDS_TIME_RE.search(r.text)
                   for m in [_CLOCK_RE.search(r.text)] if m and int(m.group(1)) < 24 and int(m.group(2)) < 60), None)
    ticket_no = next((m.group(1) or m.group(2) for r in rows for m in [_ONCF_TICKET_NO_RE.search(r.text)] if m), None)
    return {"price": price, "price_box": price_box, "guessed": guessed, "date": date, "time": depart,
            "ticket_no": ticket_no}


def _apply_oncf(out: dict, rows: list[Row]) -> None:
    t = read_oncf_ticket(rows)
    out["merchant"] = "ONCF"
    out["currency"] = "MAD"
    out["document_type"] = "oncf_ticket"
    if t["date"]:
        out["date"] = t["date"]
    out["time"] = t["time"]          # the departure, or nothing: the generic reader would take the sale time
    if t["ticket_no"]:
        out["receipt_no"] = t["ticket_no"]
    recon = out["reconciliation"]
    recon.update({"line_items": [], "line_items_sum": None, "total_matches_sum": None, "total_estimated": False})
    if t["price"] is None:
        return                                        # keep whatever the generic parser found, it gets reviewed
    b = t["price_box"]
    conf = min(b.conf, ONCF_GUESS_CONF) if t["guessed"] else b.conf
    out["total_amount"] = t["price"]
    out["total_line_raw"] = f"(ONCF ticket) {b.text}"
    recon["total_confidence"] = conf
    g = out["geometry"]
    g["total_indices"] = [b.idx]
    g["total_source_indices"] = [b.idx]
    flags = ["No \"Prix\" label was readable: the fare was taken from its place on the ticket. Check it."] if t["guessed"] else []
    g["total_check"] = {"status": "suspect" if t["guessed"] else "ok", "mode": g["total_check"].get("mode", "normal"),
                        "flags": flags, "suggestion": None, "reconstructed": None, "confidence": conf,
                        "trusted": not t["guessed"], "source_indices": [b.idx]}


def _empty_check(guess: bool) -> dict:
    return {"status": "missing", "mode": "deleted_ink" if guess else "normal", "flags": [],
            "suggestion": None, "reconstructed": None, "confidence": None,
            "trusted": False, "source_indices": []}


def parse_receipt_geometric(items: list[tuple], debug: bool = False,
                            guess_missing: bool = False) -> dict:
    """items: [(polygon_or_bbox, text, confidence), ...] straight from OCR.

    guess_missing=True is the "deleted ink" mode: when the evidence says some
    characters of the total are hidden, the total is rebuilt from the payment
    line / item sum and flagged. Without it the parser only reports."""
    boxes, angle = build_boxes(items)
    boxes = drop_side_receipts(boxes)
    rows = group_rows(boxes)
    if not rows:
        return {"parser": "geometry", "merchant": None, "date": None, "total_amount": None,
                "currency": "MAD", "total_line_raw": None, "reconciliation": {},
                "geometry": {"skew_deg": 0.0, "n_rows": 0, "total_check": _empty_check(guess_missing),
                             "total_source_indices": []}}

    join_split_amounts(rows)      # before the merge: 'TOTAL 9 .00' must not look label-only
    rows = merge_drifted_columns(rows)
    classify_rows(rows)
    repair_decimal_less(rows)
    repair_total_neighbours(rows)
    classify_rows(rows)          # again: repaired amounts can link a lone TOTAL label to its value
    mark_price_column(rows)
    best, runner = find_total(rows)

    # A TOTAL label exists but its number is gone: the "best" amount found is
    # just some item, not the total.
    pre = []
    label_only = any(
        r.kw and not r.amounts and r.eligible and not any(o.link_src is r for o in rows)
        for r in rows
    )
    if best and best.row.kw == 0 and best.row.linked_kw == 0 and label_only:
        best, runner = None, None
        pre.append("A TOTAL label was found but its amount isn't readable.")

    applied, check = analyze_total(rows, best, guess_missing, tuple(pre))
    if applied is not None and best is not None:
        if check["demote_best"]:
            best = None            # the amount the scorer picked is really a line item
        else:
            best = Candidate(best.row, applied, best.score,
                             {**best.parts, "reconstructed_from": best.value})

    trusted = check["trusted"] or (check["confidence"] or 0) >= CONF_TWO_SOURCES
    recon = reconcile(rows, best, guess_missing, trusted)
    if check["confidence"] is not None:
        old = recon.get("total_confidence")
        recon["total_confidence"] = check["confidence"] if old is None else min(old, check["confidence"])

    total_amount = best.value if best else None
    if best:
        src = best.row.link_src
        total_raw = f"{src.text} | {best.row.text}" if src else best.row.text
    else:
        total_raw = None

    est = recon.pop("_estimated_total_value", None)
    if applied is not None and best is None:
        total_amount = applied
        total_raw = f"(reconstructed from {check['reconstructed']['method']})"
        recon["total_estimated"] = True
        if recon["line_items_sum"] is not None:
            recon["total_matches_sum"] = abs(applied - recon["line_items_sum"]) <= AMOUNT_TOLERANCE
    elif est is not None and applied is None:
        total_amount = est
        total_raw = f"(estimated from {len(recon['line_items'])} line items — total on receipt unreadable)"
        if _RANK[check["status"]] < _RANK["missing"]:
            check["status"] = "missing"
        check["flags"][:] = [f for f in check["flags"] if "isn't readable on this receipt" not in f]
        check["flags"].append(f"The total isn't readable (or has low confidence); estimated {_fmt(est)} "
                              "from the line items. Some characters may be missing.")
        check["confidence"] = CONF_SUM_ONLY_MISSING
        recon["total_confidence"] = CONF_SUM_ONLY_MISSING
    elif applied is not None and best is not None:
        total_raw = f"{total_raw} (reconstructed {_fmt(applied)})"

    check.pop("demote_best", None)
    texts = [r.text for r in rows]
    oncf = is_oncf_ticket(texts)
    out = {
        "parser": "geometry",
        "merchant": find_merchant(rows),
        "date": extract_date(texts),
        "time":extract_time(texts),
        "receipt_no": extract_receipt_no(texts),
        "total_amount": total_amount,
        "currency": extract_currency(texts),
        "total_line_raw": total_raw,
        "reconciliation": recon,
        "geometry": {
            "skew_deg": round(math.degrees(angle), 2),
            "n_rows": len(rows),
            "total_score": round(best.score, 2) if best else None,
            "total_margin": round(best.score - runner.score, 2) if best and runner else None,
            "total_indices": (
                sorted({b.idx for b in best.row.boxes}
                       | ({b.idx for b in best.row.link_src.boxes} if best.row.link_src else set()))
                if best else []),
            "total_source_indices": check["source_indices"],
            "total_check": check,
            "total_parts": best.parts if best else None,
            "runner_up": {"value": runner.value, "text": runner.row.text,
                          "score": round(runner.score, 2)} if runner else None,
        },
    }
    if oncf:
        _apply_oncf(out, rows)
    if debug:
        out["merchant_candidates"] = merchant_candidates(rows)
        out["rows"] = [
            {"y": round(r.y, 1), "text": r.text,
             "kind": "after_end" if r.after_end else "ignored" if r.ignored
             else "total" if (r.kw or r.linked_kw) else "off_column" if r.off_column else "item" if r.value is not None else "text"}
            for r in rows
        ]
    return out


def parse_paddle_result(result, debug: bool = False, guess_missing: bool = False) -> dict:
    return parse_receipt_geometric(paddle_result_to_items(result), debug=debug,
                                   guess_missing=guess_missing)


def parse_receipt(data, confidences=None, debug: bool = False, guess_missing: bool = False) -> dict:
    """Replacement for parser.parse_receipt. Needs BOXES, not text lines:

      - the raw PaddleOCR result (what ocr.predict(...) returns)
      - or [(polygon_or_bbox, text, conf), ...]

    `confidences` is accepted only so old call sites don't break; it is
    ignored (confidences come from the OCR result itself).
    Passing a list of strings raises, on purpose, so the old text-only path
    can never run by accident.
    """
    if data and isinstance(data[0], str):
        raise TypeError(
            "receipt_geometry.parse_receipt needs the PaddleOCR result "
            "(boxes), not a list of text lines. Call parse_receipt(result)."
        )
    if data and isinstance(data[0], (tuple, list)) and len(data[0]) == 3 and isinstance(data[0][1], str):
        return parse_receipt_geometric(data, debug=debug, guess_missing=guess_missing)
    return parse_paddle_result(data, debug=debug, guess_missing=guess_missing)


# ----------------------------------------------------------------------------
# Self-test on synthetic receipts (no OCR needed):  python receipt_geometry.py
# (assertions live in test_receipt_geometry.py)
# ----------------------------------------------------------------------------
def _synthetic(rows_spec, tilt_deg=0.0, line_h=40, box_h=24, x_off=50, big_first=True):
    """rows_spec: list of rows; each row is a list of (text, x_left, width)."""
    items = []
    t = math.radians(tilt_deg)
    c, s = math.cos(t), math.sin(t)
    for i, row in enumerate(rows_spec):
        y = 80 + i * line_h
        h = box_h * (1.6 if (i == 0 and big_first) else 1.0)
        for cell in row:
            text, x, w = cell[:3]
            dy = cell[3] if len(cell) > 3 else 0.0   # optional vertical drift of this cell
            x += x_off
            pts = [[x, y + dy], [x + w, y + dy], [x + w, y + h + dy], [x, y + h + dy]]
            pts = [[px * c - py * s, px * s + py * c] for px, py in pts]
            items.append((pts, text, 0.95))
    return items


if __name__ == "__main__":
    import json

    L, R = 0, 330  # left label column / right amount column

    a = [
        [("MARJANE MARKET", 60, 200)],
        [("Avenue Hassan II", 40, 200)],
        [("Date: 12/09/2026 14:32", 20, 260)],
        [("Lait 1L x2", L, 150), ("15,00", R, 70)],
        [("Pain complet x1", L, 170), ("6,50", R, 60)],
        [("SOUS TOTAL", L, 140), ("21,50", R, 70)],
        [("TVA 20%", L, 100), ("4,30", R, 60)],
        [("TOTAL TTC", L, 120), ("25,80 MAD", R, 90)],
        [("MERCI POUR VOTRE VISITE", 30, 250)],
    ]
    print("--- A: tilted 4 deg, aligned rows ---")
    print(json.dumps(parse_receipt_geometric(_synthetic(a, 4.0)), indent=1, ensure_ascii=False))

    # crease drops the leading digit of the total, payment line has an OCR typo
    c = [
        [("PAUL", 90, 100)],
        [("TOTAL", L, 80), ("9.00", R, 60)],
        [("COPTANT", L, 110), ("89.00", R, 70)],
    ]
    for g in (False, True):
        out = parse_receipt_geometric(_synthetic(c), guess_missing=g)
        print(f"\n--- C: hidden digit, deleted_ink={g} -> {out['total_amount']} "
              f"{out['geometry']['total_check']['status']}")
        for f in out["geometry"]["total_check"]["flags"]:
            print("   ", f)