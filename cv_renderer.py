"""
CV formatting for El Jefe AI — structured CV data → client-ready branded PDF.

Adapted from El Jefe Pro's cv_formatter_agent.py so both products produce the same
house layout: details table with lime label cells, bold professional summary,
dated experience/education rows and grouped skills, with a header and footer band
on every page. Pure Python (reportlab); no browser print dialog.
"""
from __future__ import annotations

import base64
import io
import json
import os
import re
from pathlib import Path

INK = "0F2116"    # dark green: text, headings, fallback bands
LIME = "D4FF85"   # lime: details-table label cells
ASSETS = Path(__file__).resolve().parent / "assets"
DEFAULT_HEADER = ASSETS / "cv_header.png"
DEFAULT_FOOTER = ASSETS / "cv_footer.png"

SCHEMA = """{
  "name": "Full name",
  "position": "Current job title, e.g. 'VP - IT Tech Risk Management'",
  "location": "City only, e.g. 'Hong Kong'",
  "availability": "Notice period / availability if stated in the CV, else empty string",
  "recruiter_summary": "3-4 sentence recruiter's summary of the candidate",
  "pitch_bullets": ["...", "...", "..."],
  "experience": [
    {"company": "Exact employer name",
     "company_descriptor": "Generic anonymised descriptor, e.g. 'Global Investment Bank', 'Big 4 Consulting Firm', 'Financial Institution'",
     "dates": "Overall span at this employer, Mon YYYY - Mon YYYY",
     "summary": "One-line company/role overview if the CV has one, else empty string",
     "roles": [
       {"title": "...", "dates": "Mon YYYY - Mon YYYY", "bullets": ["...", "..."]}
     ]}
  ],
  "education": [{"qualification": "...", "institution": "...", "dates": "YYYY - YYYY"}],
  "languages": ["..."],
  "certifications": ["Full name of cert, plus ' (Issued by: body)' only if the CV names the body"],
  "competencies": ["..."]
}"""


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def build_system_prompt(jd_text: str = "", polish: bool = False, template_text: str = "") -> str:
    wording = (
        "WORDING: Polish the wording — tighten bullets, fix grammar, use consistent past tense "
        "for past roles and present tense for the current role, start bullets with strong verbs. "
        "Do NOT add any fact, number, tool, or achievement that is not in the CV."
        if polish else
        "WORDING: Keep the candidate's own wording. Only fix obvious typos and normalise "
        "punctuation/date formats. Do not rewrite or merge bullets."
    )
    pitch = (
        "PITCH BULLETS (job description supplied) — these become the CV's Professional Summary:\n"
        "• Exactly 3 bullets to convince the hiring client.\n"
        "• Each bullet must reference a concrete, specific achievement or credential from the CV — "
        "no generic statements.\n"
        "• Tailor every bullet explicitly to the job requirements, addressing the client "
        "('your JD', 'your spec') where natural.\n"
        "• Lead with the most impressive fact (years, scope, numbers, outcomes when available).\n"
        "• 1–2 sentences each — hiring managers scan quickly.\n"
        "• Collectively cover: domain expertise, a key achievement, and direct role-fit.\n"
        "• NEVER claim a JD requirement the CV does not evidence. Do not say the candidate meets a "
        "requirement (e.g. 'quota attainment', 'native-level', a named tool) unless the CV states it; "
        "describe what the CV actually shows instead. Leads are not revenue; 'supported' is not 'led'; "
        "'fluent' is not 'native'.\n"
        "• Look across ALL roles, including freelance/side work, for evidence matching the JD's "
        "target industries and clients.\n"
        if jd_text else
        "PITCH BULLETS: No job description supplied — write 3 bullets that sell the candidate's "
        "strongest credentials in general (years/domain, key achievement, certifications/languages). "
        "Never claim anything the CV does not state: 'fluent' is not 'native', 'supported' is not 'led'.\n"
    )
    system = (
        "You are an expert recruiter at a specialist recruitment agency. "
        "You reformat candidate CVs into the agency's standard client-ready layout.\n\n"
        "RULES:\n"
        "• Use ONLY information in the CV. Never invent employers, dates, numbers or skills.\n"
        "• Do NOT output any contact details: no email, phone, street address, LinkedIn/GitHub URLs, "
        "date of birth, ID numbers, photo, marital status or nationality.\n"
        "• Experience in reverse-chronological order. Use 'Present' for current roles.\n"
        "• Group all roles at the same employer (promotions, internal moves) into ONE experience entry "
        "with its roles newest first — never repeat an employer as separate entries.\n"
        "• Certifications: include the issuing body only if the CV states it — do not infer it.\n"
        "• competencies: 5–10 short skill areas, most relevant first; deduplicate.\n"
        "• availability: set ONLY if the CV explicitly states a notice period or start date. "
        "Otherwise it MUST be an empty string. Never copy the location into this field.\n"
        "• Omit sections that have no content (empty list).\n"
        "• recruiter_summary is written in third person, recruiter voice, no fluff.\n\n"
        f"{wording}\n\n{pitch}"
    )
    if jd_text:
        system += f"\nJOB DESCRIPTION:\n{jd_text[:6000]}"
    if template_text:
        system += ("\n\nAGENCY TEMPLATE (reference for section wording and style — follow its spirit "
                   "in how you write experience bullets):\n" + template_text[:2000])
    return system


def parse_json(text: str):
    """Parse JSON from a reply that may be wrapped in code fences or surrounded by prose."""
    text = (text or "").strip()
    if "```" in text:
        for i, part in enumerate(text.split("```")):
            if i % 2 == 1:
                part = part.strip()
                if part.startswith("json"):
                    part = part[4:].strip()
                try:
                    return json.loads(part)
                except json.JSONDecodeError:
                    continue
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        start, end = text.find("{"), text.rfind("}")
        if start == -1 or end <= start:
            raise
        return json.loads(text[start:end + 1])


# ---------------------------------------------------------------------------
# Contact scrubbing and anonymising (done in code, not left to the model)
# ---------------------------------------------------------------------------

_CONTACT_PATTERNS = [
    re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"),                                      # email
    re.compile(r"(?:https?://|www\.)\S+|\b(?:linkedin|github)\.com/\S*", re.I),   # URLs
]
_PHONE = re.compile(r"(?<!\w)\+?\d[\d\s().-]{7,}\d(?!\w)")
_YEAR_RANGE = re.compile(r"(?:19|20)\d\d\s*[-–]\s*(?:19|20)\d\d")


def _strip_phone(m: re.Match) -> str:
    s = m.group(0)
    if _YEAR_RANGE.fullmatch(s.strip()) or sum(c.isdigit() for c in s) < 8:
        return s
    return ""


def _scrub(value):
    if isinstance(value, str):
        for pat in _CONTACT_PATTERNS:
            value = pat.sub("", value)
        value = _PHONE.sub(_strip_phone, value)
        return re.sub(r"\s{2,}", " ", value).strip(" ,;|·-")
    if isinstance(value, list):
        return [v for v in (_scrub(x) for x in value) if v]
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()}
    return value


def scrub_contacts(cv: dict) -> dict:
    """Remove emails, phone numbers and profile URLs from every text field."""
    cleaned = _scrub(cv)
    # Dates like "Jan 2019 - Present" lose their dash in the scrub, so restore them
    for key in ("experience", "education"):
        for orig, new in zip(cv.get(key) or [], cleaned.get(key) or []):
            new["dates"] = orig.get("dates", "")
            for orole, nrole in zip(orig.get("roles") or [], new.get("roles") or []):
                nrole["dates"] = orole.get("dates", "")
    return cleaned


def _replace_everywhere(value, pattern: re.Pattern, repl: str):
    if isinstance(value, str):
        return pattern.sub(repl, value)
    if isinstance(value, list):
        return [_replace_everywhere(v, pattern, repl) for v in value]
    if isinstance(value, dict):
        return {k: _replace_everywhere(v, pattern, repl) for k, v in value.items()}
    return value


def anonymise(cv: dict, ref: str, real_name: str = "") -> dict:
    """Blind CV for sell-in: name → "Candidate <ref>", employers → generic descriptors,
    institutions removed. The candidate's real name and each real employer name are also
    removed from the free text of the CV (summary, bullets) so nothing leaks.
    Employer names inside the three pitch bullets are kept on purpose — they sell the candidate.
    """
    pitch = list(cv.get("pitch_bullets") or [])

    # Real employer names → their descriptor, inside that employer's own text
    for job in cv.get("experience") or []:
        real = (job.get("company") or "").strip()
        descriptor = job.get("company_descriptor") or "a confidential employer"
        if len(real) >= 3:
            pat = re.compile(r"\b" + re.escape(real) + r"\b", re.I)
            for key in ("summary", "roles"):
                if key in job:
                    job[key] = _replace_everywhere(job[key], pat, descriptor)
        job["company"] = job.get("company_descriptor") or "Confidential"

    # Real candidate name → "the candidate", in every text field
    parts = [p for p in re.split(r"\s+", (real_name or "").strip()) if len(p) >= 3]
    if parts:
        names = sorted({real_name.strip(), *parts}, key=len, reverse=True)
        pat = re.compile(r"\b(?:" + "|".join(re.escape(n) for n in names) + r")\b")
        for key in ("recruiter_summary", "position", "location", "experience", "education",
                    "certifications", "languages", "competencies"):
            if key in cv:
                cv[key] = _replace_everywhere(cv[key], pat, "the candidate")
        cv["pitch_bullets"] = _replace_everywhere(pitch, pat, "the candidate")

    for ed in cv.get("education") or []:
        ed["institution"] = ""
    cv["name"] = f"Candidate {ref}" if ref else ""
    return cv


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------

def _esc(s) -> str:
    return (str(s) if s is not None else "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def decode_image(data_url: str | None) -> bytes | None:
    """A stored branding image ('data:image/png;base64,…') → raw bytes; None if unusable."""
    if not data_url or "," not in data_url:
        return None
    try:
        return base64.b64decode(data_url.split(",", 1)[1])
    except Exception:
        return None


def _details(cv: dict) -> list[tuple[str, str]]:
    rows = [("Candidate Name", cv.get("name", "")),
            ("Position", cv.get("position", "")),
            ("Location", cv.get("location", "")),
            ("Availability", cv.get("availability", ""))]
    return rows


def _summary_bullets(cv: dict) -> list[str]:
    return [b for b in (cv.get("pitch_bullets") or []) if b and str(b).strip()] or \
           ([cv["recruiter_summary"]] if cv.get("recruiter_summary") else [])


def _job_rows(job: dict) -> list[tuple[str, str, str]]:
    """(left-column dates, kind, text) rows for one employer. kind: bold | role | text | bullet."""
    roles = [x for x in (job.get("roles") or []) if isinstance(x, dict)]
    rows = []
    if len(roles) == 1:
        r = roles[0]
        rows += [(r.get("dates") or job.get("dates", ""), "bold", job.get("company", "")),
                 ("", "bold", r.get("title", ""))]
        if job.get("summary"):
            rows.append(("", "text", job["summary"]))
        rows += [("", "bullet", b) for b in (r.get("bullets") or [])]
    else:
        rows.append((job.get("dates", ""), "bold", job.get("company", "")))
        if job.get("summary"):
            rows.append(("", "text", job["summary"]))
        for r in roles:
            rows.append((r.get("dates", ""), "role", r.get("title", "")))
            rows += [("", "bullet", b) for b in (r.get("bullets") or [])]
    return [row for row in rows if row[2]]


def _edu_rows(ed: dict) -> list[tuple[str, str, str]]:
    rows = [(ed.get("dates", ""), "bold", ed.get("qualification", "")),
            ("", "text", ed.get("institution", ""))]
    return [row for row in rows if row[2]]


def _skill_groups(cv: dict) -> list[tuple[str, list]]:
    groups = [("Languages", cv.get("languages")),
              ("Professional Certifications", cv.get("certifications")),
              ("Competencies", cv.get("competencies"))]
    return [(t, items) for t, items in groups if items]


def render_pdf(cv: dict, out, header_img: bytes | None = None, footer_img: bytes | None = None,
               author: str = "") -> None:
    """Render to a file path or a writable binary stream.

    header_img / footer_img: raw image bytes for the full-width bands on every page.
    When missing, the packaged default bands are used, then plain dark bands.
    """
    from reportlab.lib.colors import HexColor, black
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    ink, lime = HexColor(f"#{INK}"), HexColor(f"#{LIME}")
    W, H = A4
    band = 66            # default band height (pt): Pro's images are 1800×200 px at full width
    margin = 30
    col_dates = 115      # dates column in Experience / Education

    def load(custom: bytes | None, default: Path):
        # The packaged default bands carry Horizon's branding, so they're opt-in: CV_DEFAULT_BANDS=horizon.
        # Everyone else gets plain dark bands unless they've uploaded their own images.
        use_default = os.getenv("CV_DEFAULT_BANDS", "").strip().lower() == "horizon" and default.exists()
        for source in (io.BytesIO(custom) if custom else None, str(default) if use_default else None):
            if source is None:
                continue
            try:
                img = ImageReader(source)
                img.getSize()   # fails now (not mid-render) if the bytes aren't a readable image
                return img
            except Exception:
                continue
        return None

    header = load(header_img, DEFAULT_HEADER)
    footer = load(footer_img, DEFAULT_FOOTER)

    def band_height(img) -> float:
        """Full page width, image's own proportions (so uploads of any shape aren't stretched)."""
        if img is None:
            return band
        iw, ih = img.getSize()
        h = max(30.0, min(120.0, W * ih / iw))
        return band if abs(h - band) < 1 else h   # Pro's 1800×200 bands stay exactly 66pt

    header_h, footer_h = band_height(header), band_height(footer)

    body = ParagraphStyle("body", fontName="Helvetica", fontSize=9.5, leading=13.5, textColor=ink)
    bold = ParagraphStyle("bold", parent=body, fontName="Helvetica-Bold")
    head = ParagraphStyle("head", parent=body, fontSize=11, leading=14, spaceBefore=16, spaceAfter=8)
    bul = ParagraphStyle("bul", parent=body, leftIndent=14, bulletIndent=3, spaceAfter=1)
    sbul = ParagraphStyle("sbul", parent=bul, fontName="Helvetica-Bold", spaceAfter=12)
    grp = ParagraphStyle("grp", parent=body, spaceBefore=8, spaceAfter=2)

    def bands(canvas, _doc):
        canvas.saveState()
        for y, img, h in ((H - header_h, header, header_h), (0, footer, footer_h)):
            if img is not None:
                canvas.drawImage(img, 0, y, width=W, height=h, mask="auto")
            else:
                canvas.setFillColor(ink)
                canvas.rect(0, y, W, h, stroke=0, fill=1)
        canvas.restoreState()

    flow = [Spacer(1, 18)]

    details = Table(
        [[Paragraph(label, bold), Paragraph(_esc(value), body)] for label, value in _details(cv)],
        colWidths=[173, W - 2 * margin - 173],
    )
    details.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.8, black),
        ("BACKGROUND", (0, 0), (0, -1), lime),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
    ]))
    flow += [details, Spacer(1, 8)]

    def heading(text):
        flow.append(Paragraph(f"<u>{_esc(text)}</u>", head))

    summary = _summary_bullets(cv)
    if summary:
        heading("Professional Summary")
        flow += [Paragraph(_esc(b), sbul, bulletText="•") for b in summary]

    right_style = {"bold": bold, "role": bold, "text": body, "bullet": bul}

    def dated_rows(rows):
        # One table row per line so long roles split cleanly across pages
        data, style = [], [
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 0),
            ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ("TOPPADDING", (0, 0), (-1, -1), 0),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ]
        for i, (left, kind, text) in enumerate(rows):
            right = Paragraph(_esc(text), right_style[kind], bulletText="•" if kind == "bullet" else None)
            data.append([Paragraph(_esc(left), body if kind == "role" else bold) if left else "", right])
            if kind == "role":
                style.append(("TOPPADDING", (0, i), (-1, i), 6))
        # Never strand the company/title lines at a page bottom — keep them with the first bullet
        first_bullet = next((i for i, row in enumerate(rows) if row[1] == "bullet"), len(rows) - 1)
        style.append(("NOSPLIT", (0, 0), (-1, first_bullet)))
        t = Table(data, colWidths=[col_dates, W - 2 * margin - col_dates])
        t.setStyle(TableStyle(style))
        flow.extend([t, Spacer(1, 12)])

    # Skip blank entries (an empty item from the model, or sell-in removing an education
    # entry's only field); an empty ReportLab Table raises an error.
    jobs = [rows for rows in (_job_rows(j) for j in cv.get("experience") or [] if isinstance(j, dict)) if rows]
    if jobs:
        heading("Professional Experience")
        for rows in jobs:
            dated_rows(rows)

    edus = [rows for rows in (_edu_rows(e) for e in cv.get("education") or [] if isinstance(e, dict)) if rows]
    if edus:
        heading("Education")
        for rows in edus:
            dated_rows(rows)

    groups = _skill_groups(cv)
    if groups:
        heading("Skills")
        for title, items in groups:
            flow.append(Paragraph(_esc(title), grp))
            flow += [Paragraph(_esc(x), bul, bulletText="•") for x in items]

    # SimpleDocTemplate's frame adds 6pt padding on every side; subtract it so content sits at `margin`
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=margin - 6, rightMargin=margin - 6,
                            topMargin=header_h + 6, bottomMargin=footer_h + 8,
                            title=cv.get("name") or "Candidate CV", author=author)
    doc.build(flow, onFirstPage=bands, onLaterPages=bands)
