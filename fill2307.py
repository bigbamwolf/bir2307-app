"""BIR Form 2307 fill engine (pure, headless, reusable).

Single source of truth for filling a blank 2307 ``template.pdf`` via a reportlab
overlay merged with pypdf. No Streamlit, no suppliers.json, no signature, no
flatten, no QR, no transaction stamp. Text fill only.

Both callers share this one module (CITADEL SEAL Q1 = shared module):
  * the standalone bir2307 Streamlit app (manual self-serve tool), and
  * the CITADEL/SEAL supplier-portal auto-issuance job (later step).

Coordinate map, TIN-segment renderer, and quarter/column logic are carried over
UNCHANGED from the proven app so output matches the existing app byte-for-byte
in layout.

No opinionated defaults: the EWT rate and the ATC are PARAMETERS. The module
hardcodes neither. The payor (Pixelens) is a default dict the caller may
override.

Public API:
    fill_2307(payee, period, amount, atc, ewt_rate, payor=None) -> bytes
where
    payee  = {"legal_name": str, "tin": str, "address": str, "zip": str}
    period = {"month": 1-12, "year": int}  OR  {"quarter": 1-4, "year": int}
returns the filled 2307 PDF as bytes (2 pages, 612 x 936).
"""

from __future__ import annotations

import io
import os

from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen import canvas

# Template lives next to this module so both callers resolve it identically.
_TEMPLATE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "template.pdf")

# ── PDF layout constants ──────────────────────────────────────────────
PAGE_W = 612
PAGE_H = 936  # legal-ish size from the template

FONT = "Helvetica"
FONT_SIZE = 7

# Payor is always Pixelens unless the caller overrides it. This is a constant
# identity, not a business-rule default (rate/ATC/threshold), so it stays here
# as an overridable dict.
PAYOR = {
    "name": "PIXELENS CREATIVE ADVERTISING INC.",
    "tin": "619-447-904-00000",
    "address": "G8-4 2ND FLOOR GEMS PLAZA CIRCUMFERENTIAL ROAD SAN JOSE (POB.) CITY OF ANTIPOLO RIZAL",
    "zip": "1870",
}

CORP_KEYWORDS = ["INCORPORATED", "INC.", "INC", "CORP.", "CORP", "CORPORATION"]

MONTHS = [
    "January", "February", "March",
    "April",   "May",      "June",
    "July",    "August",   "September",
    "October", "November", "December",
]

QUARTER_END_DAY = {3: 31, 6: 30, 9: 30, 12: 31}

# ── Field coordinates (reportlab: y = 0 at bottom) ───────────────────
# All x/y derived from pdfplumber rect/edge analysis of template.pdf.
# DO NOT CHANGE: identical to the proven app so layout matches byte-for-byte.

# Dates - 8 digit boxes per date (MMDDYYYY, slashes pre-printed on form)
FROM_DATE_X = 151.5
TO_DATE_X   = 399.1
DATE_Y      = 820        # reportlab baseline (box spans rl y=813.7-829.6)
DATE_BOX_W  = 13.16      # exact: 105.3pt / 8 boxes

# TIN - 4 segments, each box measured from actual PDF rectangles
TIN_SEGS = [
    (207.2, 13.2),    # seg 1: 3 digits  (39.6pt / 3)
    (258.9, 13.2),    # seg 2: 3 digits
    (310.2, 13.2),    # seg 3: 3 digits
    (361.5, 14.78),   # seg 4: 5 digits  (73.9pt / 5)
]
PAYEE_TIN_SEGS = TIN_SEGS
PAYEE_TIN_Y    = 787     # reportlab baseline (box spans rl y=783.1-798.7)

PAYEE_NAME_X = 38
PAYEE_NAME_Y = 758

PAYEE_ADDR_X = 38
PAYEE_ADDR_Y = 728

PAYEE_ZIP_X  = 541.8
PAYEE_ZIP_Y  = 728
ZIP_BOX_W    = 12.5    # 50pt / 4 digits

# Payor TIN - same x segments, different y
PAYOR_TIN_SEGS = TIN_SEGS
PAYOR_TIN_Y    = 670     # reportlab baseline (box spans rl y=667.5-683.5)

PAYOR_NAME_X = 38
PAYOR_NAME_Y = 642

PAYOR_ADDR_X = 38
PAYOR_ADDR_Y = 614

PAYOR_ZIP_X  = 541.8
PAYOR_ZIP_Y  = 614

# Part III - column right edges measured from PDF vertical lines
P3_Y     = 560
P3_ATC_X = 181    # left-align in ATC column  (col x=181-220)
P3_M1_X  = 290    # right-align 1st month     (col right edge x=292)
P3_M2_X  = 364    # right-align 2nd month     (col right edge x=366)
P3_M3_X  = 436    # right-align 3rd month     (col right edge x=438)
P3_TOT_X = 508    # right-align total         (col right edge x=510)
P3_TAX_X = 594    # right-align tax withheld  (col right edge x=596)


# ── ATC helper (kept for the manual tool; SEAL passes the supplier's ATC) ──

def get_atc(supplier_name: str) -> str:
    """Derive a default ATC from the entity name. The manual Streamlit tool
    uses this; SEAL passes the supplier's registered ATC explicitly instead."""
    upper = (supplier_name or "").upper()
    for kw in CORP_KEYWORDS:
        if kw in upper:
            return "WC120"
    return "WI120"


# ── Quarter logic ─────────────────────────────────────────────────────

def quarter_info(month_num: int, year: int):
    """Return (from_mmddyyyy, to_mmddyyyy, month_in_quarter, quarter_num)."""
    q           = (month_num - 1) // 3 + 1
    m_in_q      = (month_num - 1) % 3 + 1
    q_start_m   = (q - 1) * 3 + 1
    q_end_m     = q * 3
    q_end_d     = QUARTER_END_DAY[q_end_m]
    from_str    = f"{q_start_m:02d}01{year}"
    to_str      = f"{q_end_m:02d}{q_end_d:02d}{year}"
    return from_str, to_str, m_in_q, q


def _quarter_span(quarter: int, year: int):
    """Return (from_mmddyyyy, to_mmddyyyy) for a whole quarter."""
    q_start_m = (quarter - 1) * 3 + 1
    q_end_m   = quarter * 3
    q_end_d   = QUARTER_END_DAY[q_end_m]
    from_str  = f"{q_start_m:02d}01{year}"
    to_str    = f"{q_end_m:02d}{q_end_d:02d}{year}"
    return from_str, to_str


def _resolve_period(period: dict):
    """Resolve a period dict into (from_str, to_str, month_in_quarter).

    Accepts {"month": 1-12, "year"} (preferred, fixes the exact column) or
    {"quarter": 1-4, "year"} (no month -> amount lands in the quarter's 1st
    month column, M1). Raises ValueError on a malformed period.
    """
    year = period.get("year")
    if year is None:
        raise ValueError("period must include 'year'")
    month = period.get("month")
    if month is not None:
        month = int(month)
        if not 1 <= month <= 12:
            raise ValueError("period 'month' must be 1-12")
        from_str, to_str, m_in_q, _ = quarter_info(month, int(year))
        return from_str, to_str, m_in_q
    quarter = period.get("quarter")
    if quarter is not None:
        quarter = int(quarter)
        if not 1 <= quarter <= 4:
            raise ValueError("period 'quarter' must be 1-4")
        from_str, to_str = _quarter_span(quarter, int(year))
        return from_str, to_str, 1
    raise ValueError("period must include either 'month' or 'quarter'")


# ── Drawing helpers ───────────────────────────────────────────────────

def _draw_date(c, mmddyyyy: str, start_x: float, y: float):
    """Write 8 date digits into individual boxes."""
    half = (DATE_BOX_W - 4) / 2   # centre in box (4 ~ char width at 7 pt)
    for i, ch in enumerate(mmddyyyy):
        c.drawString(start_x + i * DATE_BOX_W + half, y, ch)


def _draw_tin(c, tin: str, segs, y: float):
    """Write TIN digits into the four box-segments.

    TIN is treated as a string and drawn character-by-character; it is never
    coerced to int, so leading zeros are preserved.
    """
    parts = (str(tin or "").strip().split("-") + ["", "", "", ""])[:4]
    for part, (seg_x, bw) in zip(parts, segs):
        half = (bw - 4) / 2
        for j, ch in enumerate(part.strip()):
            c.drawString(seg_x + j * bw + half, y, ch)


def _draw_zip(c, zip_code: str, start_x: float, y: float):
    """Write ZIP digits into individual boxes (string, leading zeros kept)."""
    half = (ZIP_BOX_W - 4) / 2
    for i, ch in enumerate(str(zip_code or "").strip()):
        c.drawString(start_x + i * ZIP_BOX_W + half, y, ch)


def _draw_right(c, text: str, right_x: float, y: float):
    """Right-align text at right_x."""
    w = c.stringWidth(text, FONT, FONT_SIZE)
    c.drawString(right_x - w, y, text)


def _fmt(amount: float) -> str:
    return f"{amount:,.2f}"


# ── Core fill ─────────────────────────────────────────────────────────

def fill_2307(payee: dict, period: dict, amount, atc: str, ewt_rate,
              payor: dict | None = None) -> bytes:
    """Fill a blank BIR 2307 and return the PDF as bytes (2 pages, 612x936).

    Text fill only: no signature, no flatten, no QR, no transaction stamp.

    Args:
        payee:    {"legal_name", "tin", "address", "zip"}. ``name`` is accepted
                  as an alias for ``legal_name`` (the standalone app's shape).
        period:   {"month": 1-12, "year"} or {"quarter": 1-4, "year"}.
        amount:   income payment / tax base (the Part III amount).
        atc:      Alphanumeric Tax Code (parameter, never defaulted here).
        ewt_rate: expanded withholding tax rate as a fraction, e.g. 0.02
                  (parameter, never defaulted here).
        payor:    overrides the default Pixelens payor dict when provided.

    Returns:
        bytes of the filled 2307 PDF.
    """
    if atc is None or str(atc).strip() == "":
        raise ValueError("atc is required (no default)")
    if ewt_rate is None:
        raise ValueError("ewt_rate is required (no default)")

    payor = payor or PAYOR
    amount = float(amount)
    ewt_rate = float(ewt_rate)

    payee_name = payee.get("legal_name", payee.get("name", ""))

    from_str, to_str, m_in_q = _resolve_period(period)
    tax   = round(amount * ewt_rate, 2)
    total = amount

    # Build overlay canvas
    packet = io.BytesIO()
    c = canvas.Canvas(packet, pagesize=(PAGE_W, PAGE_H))
    c.setFont(FONT, FONT_SIZE)

    # Period
    _draw_date(c, from_str, FROM_DATE_X, DATE_Y)
    _draw_date(c, to_str,   TO_DATE_X,   DATE_Y)

    # Payee
    _draw_tin(c, payee.get("tin", ""), PAYEE_TIN_SEGS, PAYEE_TIN_Y)
    c.drawString(PAYEE_NAME_X, PAYEE_NAME_Y, payee_name)
    c.drawString(PAYEE_ADDR_X, PAYEE_ADDR_Y, payee.get("address", ""))
    _draw_zip(c, payee.get("zip", ""), PAYEE_ZIP_X, PAYEE_ZIP_Y)

    # Payor
    _draw_tin(c, payor["tin"], PAYOR_TIN_SEGS, PAYOR_TIN_Y)
    c.drawString(PAYOR_NAME_X, PAYOR_NAME_Y, payor["name"])
    c.drawString(PAYOR_ADDR_X, PAYOR_ADDR_Y, payor["address"])
    _draw_zip(c, payor["zip"], PAYOR_ZIP_X, PAYOR_ZIP_Y)

    # Part III
    c.drawString(P3_ATC_X, P3_Y, atc)
    if m_in_q == 1:
        _draw_right(c, _fmt(amount), P3_M1_X, P3_Y)
    elif m_in_q == 2:
        _draw_right(c, _fmt(amount), P3_M2_X, P3_Y)
    else:
        _draw_right(c, _fmt(amount), P3_M3_X, P3_Y)
    _draw_right(c, _fmt(total), P3_TOT_X, P3_Y)
    _draw_right(c, _fmt(tax),   P3_TAX_X, P3_Y)

    c.save()
    packet.seek(0)

    # Merge overlay with the blank template
    template = PdfReader(_TEMPLATE)
    overlay  = PdfReader(packet)
    writer   = PdfWriter()

    page = template.pages[0]
    page.merge_page(overlay.pages[0])
    writer.add_page(page)
    for i in range(1, len(template.pages)):
        writer.add_page(template.pages[i])

    out = io.BytesIO()
    writer.write(out)
    out.seek(0)
    return out.read()
