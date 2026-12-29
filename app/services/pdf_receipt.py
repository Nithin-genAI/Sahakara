"""Aesthetic single-page A4 complaint acknowledgement PDF generator (pure pypdf)."""

# app/services/pdf_receipt.py
import io
import textwrap
from datetime import datetime, timedelta, timezone

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from app.schemas import ExtractedCaseRecord

IST = timezone(timedelta(hours=5, minutes=30))

PAGE_W = 595.0
PAGE_H = 842.0
MARGIN = 40.0
CONTENT_W = PAGE_W - (2 * MARGIN)

# Clean civic palette (deep navy, warm gold, slate, soft tint)
NAVY = (0.059, 0.161, 0.259)       # #0F2942
GOLD = (0.851, 0.643, 0.255)       # #D9A441
SLATE = (0.310, 0.369, 0.439)      # #4F5E70
INK = (0.102, 0.133, 0.173)        # #1A222C
BORDER = (0.835, 0.863, 0.898)     # #D5DCE5
CARD_BG = (0.973, 0.980, 0.992)    # #F8FAFD
STRIP_BG = (0.941, 0.957, 0.980)   # #F0F4FA
GREEN_BG = (0.878, 0.957, 0.906)   # #E0F4E7
GREEN_FG = (0.086, 0.396, 0.204)   # #166534
WHITE = (1.0, 1.0, 1.0)


def _pdf_text(value: object) -> str:
    """Normalize text for WinAnsi Type1 Helvetica and escape PDF literal delimiters."""
    s = str(value if value is not None else "-")
    replacements = {
        "\u20b9": "INR ",
        "\u2014": "-",
        "\u2013": "-",
        "\u2018": "'",
        "\u2019": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u2022": "-",
        "\u00a0": " ",
    }
    for src, dst in replacements.items():
        s = s.replace(src, dst)
    s = " ".join(s.replace("\r", " ").replace("\n", " ").split())
    # Keep characters encodable in latin-1/cp1252; drop unsupported scripts gracefully
    safe = s.encode("cp1252", errors="ignore").decode("cp1252")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _safe_str(value: object, fallback: str = "-") -> str:
    s = str(value or "").strip()
    if not s:
        return fallback
    cleaned = s.encode("cp1252", errors="ignore").decode("cp1252").strip()
    return cleaned or fallback


def _fmt_rgb(rgb: tuple[float, float, float]) -> str:
    return f"{rgb[0]:.3f} {rgb[1]:.3f} {rgb[2]:.3f}"


def _rect(x: float, y: float, w: float, h: float, fill=None, stroke=None, lw: float = 0.6) -> str:
    ops: list[str] = ["q"]
    if fill is not None:
        ops.append(f"{_fmt_rgb(fill)} rg")
    if stroke is not None:
        ops.append(f"{_fmt_rgb(stroke)} RG {lw:.2f} w")
    ops.append(f"{x:.2f} {y:.2f} {w:.2f} {h:.2f} re")
    if fill is not None and stroke is not None:
        ops.append("B")
    elif fill is not None:
        ops.append("f")
    else:
        ops.append("S")
    ops.append("Q")
    return "\n".join(ops)


def _line(x1: float, y1: float, x2: float, y2: float, color=BORDER, lw: float = 0.6) -> str:
    return f"q {_fmt_rgb(color)} RG {lw:.2f} w {x1:.2f} {y1:.2f} m {x2:.2f} {y2:.2f} l S Q"


def _draw_text(
    x: float,
    y: float,
    text: object,
    size: float = 9.5,
    font: str = "F1",
    color=INK,
) -> str:
    return f"BT /{font} {size:.1f} Tf {_fmt_rgb(color)} rg {x:.2f} {y:.2f} Td ({_pdf_text(text)}) Tj ET"


def _approx_text_width(text: str, size: float) -> float:
    return len(text) * size * 0.52


def _draw_text_right(
    right_x: float,
    y: float,
    text: object,
    size: float = 9.5,
    font: str = "F1",
    color=INK,
) -> str:
    safe = _safe_str(text, "")
    return _draw_text(right_x - _approx_text_width(safe, size), y, safe, size=size, font=font, color=color)


def _draw_section_header(cmds: list[str], y: float, title: str) -> float:
    cmds.append(_rect(MARGIN, y - 14, 3, 12, fill=GOLD))
    cmds.append(_draw_text(MARGIN + 9, y - 11.5, title.upper(), size=8.5, font="F2", color=NAVY))
    cmds.append(_line(MARGIN, y - 19, PAGE_W - MARGIN, y - 19, color=BORDER, lw=0.6))
    return y - 28


def _draw_kv_grid(cmds: list[str], y: float, rows: list[tuple[str, str]]) -> float:
    """Draw a clean 2-column key-value grid card."""
    if not rows:
        return y
    row_h = 34.0
    pairs = [rows[i : i + 2] for i in range(0, len(rows), 2)]
    box_h = (len(pairs) * row_h) + 12.0
    box_y = y - box_h
    cmds.append(_rect(MARGIN, box_y, CONTENT_W, box_h, fill=CARD_BG, stroke=BORDER, lw=0.6))

    col_w = CONTENT_W / 2.0
    for idx, pair in enumerate(pairs):
        row_top = y - 6.0 - (idx * row_h)
        if idx > 0:
            cmds.append(_line(MARGIN + 12, row_top + 2, PAGE_W - MARGIN - 12, row_top + 2, color=BORDER, lw=0.4))
        for col_idx, (label, val) in enumerate(pair):
            cx = MARGIN + 14 + (col_idx * col_w)
            cmds.append(_draw_text(cx, row_top - 10, label.upper(), size=6.8, font="F2", color=SLATE))
            wrapped = textwrap.wrap(_safe_str(val), width=40) or ["-"]
            cmds.append(_draw_text(cx, row_top - 22, wrapped[0], size=9.2, font="F1", color=INK))
    return box_y - 16


def _build_stream(record: ExtractedCaseRecord) -> bytes:
    now_ist = datetime.now(IST)
    submitted_str = now_ist.strftime("%d %b %Y, %I:%M %p IST")
    cmds: list[str] = []

    # --- Header Banner ---
    banner_h = 84.0
    banner_y = PAGE_H - banner_h
    cmds.append(_rect(0, banner_y, PAGE_W, banner_h, fill=NAVY))
    cmds.append(_rect(0, banner_y - 4, PAGE_W, 4, fill=GOLD))

    cmds.append(_draw_text(MARGIN, PAGE_H - 36, "CYBERCRIME COMPLAINT ACKNOWLEDGEMENT", size=14.5, font="F2", color=WHITE))
    cmds.append(_draw_text(MARGIN, PAGE_H - 54, "Golden-Hour Intake Receipt  |  NCRP-Aligned Record", size=9.0, font="F1", color=(0.82, 0.87, 0.93)))

    # Status pill (top-right inside header)
    pill_w, pill_h = 132.0, 22.0
    pill_x = PAGE_W - MARGIN - pill_w
    pill_y = PAGE_H - 52
    cmds.append(_rect(pill_x, pill_y, pill_w, pill_h, fill=GREEN_BG))
    cmds.append(_draw_text(pill_x + 12, pill_y + 7.5, "CONFIRMED & SUBMITTED", size=7.2, font="F2", color=GREEN_FG))

    # --- Summary Strip ---
    strip_h = 44.0
    strip_y = banner_y - 4 - strip_h - 14
    cmds.append(_rect(MARGIN, strip_y, CONTENT_W, strip_h, fill=STRIP_BG, stroke=BORDER, lw=0.6))
    strip_items = [
        ("CASE ID", record.case_id),
        ("SUBMITTED", submitted_str),
        ("CATEGORY", record.category.replace("_", " ").title()),
        ("READINESS", f"{int(round(record.readiness_score * 100))}%"),
    ]
    seg_w = CONTENT_W / len(strip_items)
    for i, (lbl, val) in enumerate(strip_items):
        sx = MARGIN + 12 + (i * seg_w)
        if i > 0:
            cmds.append(_line(MARGIN + (i * seg_w), strip_y + 8, MARGIN + (i * seg_w), strip_y + strip_h - 8, color=BORDER, lw=0.5))
        cmds.append(_draw_text(sx, strip_y + 27, lbl, size=6.6, font="F2", color=SLATE))
        cmds.append(_draw_text(sx, strip_y + 13, val, size=9.0, font="F2", color=NAVY))

    y = strip_y - 20

    # --- Section 1: Complainant & Incident Info ---
    y = _draw_section_header(cmds, y, "1. Complainant & Incident Details")
    id_status = (
        f"Uploaded ({record.complainant_id_type or 'Government ID'})"
        if record.complainant_id_uri
        else "Not Provided"
    )
    y = _draw_kv_grid(
        cmds,
        y,
        [
            ("Applicant Name", _safe_str(record.applicant_name)),
            ("National ID Status", id_status),
            ("Incident Date & Time", _safe_str(record.incident_timestamp)),
            ("Sub-Category", _safe_str(record.sub_category or record.category.replace("_", " ").title())),
            ("Detected Language", _safe_str(record.detected_language)),
            ("Report Status", "Ready for Response Team"),
        ],
    )

    # --- Section 2: Financial Transaction Details (when applicable) ---
    if record.category == "financial_fraud":
        y = _draw_section_header(cmds, y, "2. Financial Crime Transaction Details")
        amt = f"INR {record.monetary_loss:,.2f}" if record.monetary_loss is not None else "-"
        y = _draw_kv_grid(
            cmds,
            y,
            [
                ("Bank / Wallet / Merchant", _safe_str(record.bank_wallet_merchant)),
                ("UTR / Transaction ID", _safe_str(record.utr_number)),
                ("Transaction Date", _safe_str(record.transaction_date)),
                ("Fraud Amount", amt),
            ],
        )

    # --- Section 3: Incident Narrative ---
    section_num = 3 if record.category == "financial_fraud" else 2
    y = _draw_section_header(cmds, y, f"{section_num}. Incident Narrative")
    narrative = _safe_str(record.incident_details, "No narrative recorded.")
    wrapped_lines = textwrap.wrap(narrative, width=94)[:10]
    nar_h = max(40.0, len(wrapped_lines) * 13.0 + 18.0)
    nar_y = y - nar_h
    cmds.append(_rect(MARGIN, nar_y, CONTENT_W, nar_h, fill=CARD_BG, stroke=BORDER, lw=0.6))
    for idx, ln in enumerate(wrapped_lines):
        cmds.append(_draw_text(MARGIN + 14, y - 16 - (idx * 13.0), ln, size=8.8, font="F1", color=INK))
    y = nar_y - 16

    # --- Section 4: Evidence & Chain of Custody ---
    section_num += 1
    evidence_count = len([u for u in record.media_uris if u != record.complainant_id_uri])
    if y > 175:
        y = _draw_section_header(cmds, y, f"{section_num}. Evidence & Chain of Custody")
        hash_preview = ", ".join(h[:12] + "..." for h in (record.file_hashes or [])[:3]) or "-"
        masked_note = ", ".join(record.masked_id_types_found) if record.masked_id_types_found else "None detected"
        y = _draw_kv_grid(
            cmds,
            y,
            [
                ("Evidence Attachments", f"{evidence_count} file(s) secured"),
                ("Total Artifacts Hashed", f"{len(record.file_hashes)} SHA-256 hash(es)"),
                ("SHA-256 Hash Prefixes", hash_preview),
                ("Sensitive IDs Masked", masked_note),
            ],
        )

    # --- Section 5: Optional Suspect Details (if present and space permits) ---
    suspect = record.suspect_details
    suspect_rows: list[tuple[str, str]] = []
    if suspect.mobile_no:
        suspect_rows.append(("Suspect Mobile", suspect.mobile_no))
    if suspect.email_id:
        suspect_rows.append(("Suspect Email", suspect.email_id))
    if suspect.bank_account_no:
        suspect_rows.append(("Suspect Bank Account", suspect.bank_account_no))
    if suspect.urls_or_handles:
        suspect_rows.append(("URLs / Handles", ", ".join(suspect.urls_or_handles)))
    if suspect.address:
        suspect_rows.append(("Suspect Address", suspect.address))

    if suspect_rows and y > 140:
        section_num += 1
        y = _draw_section_header(cmds, y, f"{section_num}. Suspect Details (Optional)")
        _draw_kv_grid(cmds, y, suspect_rows[:4])

    # --- Footer ---
    footer_line_y = 66.0
    cmds.append(_line(MARGIN, footer_line_y, PAGE_W - MARGIN, footer_line_y, color=GOLD, lw=1.0))
    cmds.append(
        _draw_text(
            MARGIN,
            51,
            "For urgent financial cybercrime assistance, call the National Helpline 1930 or visit cybercrime.gov.in.",
            size=8.0,
            font="F2",
            color=NAVY,
        )
    )
    cmds.append(
        _draw_text(
            MARGIN,
            37,
            "Generated automatically from applicant-confirmed intake details. Sensitive government ID numbers are masked.",
            size=7.0,
            font="F1",
            color=SLATE,
        )
    )
    cmds.append(_draw_text_right(PAGE_W - MARGIN, 37, f"Ref: {record.case_id}", size=7.0, font="F2", color=SLATE))

    return "\n".join(cmds).encode("cp1252", errors="ignore")


def generate_case_receipt_pdf(record: ExtractedCaseRecord) -> bytes:
    """Build and return an aesthetic A4 confirmation receipt PDF using pypdf."""
    writer = PdfWriter()
    page = writer.add_blank_page(width=PAGE_W, height=PAGE_H)

    font_regular = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
    })
    font_bold = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica-Bold"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
    })
    resources = DictionaryObject({
        NameObject("/Font"): DictionaryObject({
            NameObject("/F1"): writer._add_object(font_regular),
            NameObject("/F2"): writer._add_object(font_bold),
        })
    })
    page[NameObject("/Resources")] = resources

    stream = DecodedStreamObject()
    stream.set_data(_build_stream(record))
    page[NameObject("/Contents")] = writer._add_object(stream)

    writer.add_metadata({
        "/Title": f"Cybercrime Complaint Acknowledgement - {record.case_id}",
        "/Author": "Golden-Hour Cybercrime Intake",
        "/Subject": f"Confirmed Complaint Receipt ({record.case_id})",
        "/Creator": "golden-hour-intake (pypdf)",
    })

    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()
