import anthropic
import json
import re

client = anthropic.Anthropic()
MODEL = "claude-opus-4-5"

SCREEN_SYSTEM = """You are an expert recruiter screening candidates against a job description.
Evaluate each CV and return a JSON object with:
- score: integer 0-100
- grade: "A" (75+), "B" (50-74), or "C" (below 50)
- name: candidate's full name (extract from CV)
- assessment: one sentence summary of fit
- gap_note: one sentence on the main gap or concern (null if none)
- skills: list of up to 8 key skills extracted

Return ONLY valid JSON, no markdown."""

PITCH_SYSTEM = """You are an expert recruiter writing compelling pitch bullets for candidates.
Given a CV and job description, write exactly 3 bullet points that sell this candidate to a client.
Each bullet must be specific, achievement-led, and relevant to the role.
Return JSON: {"bullets": ["bullet1", "bullet2", "bullet3"]}"""


def parse_json(text: str) -> dict:
    text = text.strip()
    match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if match:
        text = match.group(1).strip()
    return json.loads(text)


def screen_cv(jd_text: str, cv_text: str, jd_cache_key: str = None, hiring_manager_notes: str = "") -> dict:
    combined_jd = jd_text
    if hiring_manager_notes:
        combined_jd += f"\n\nSCREENING CRITERIA (treat as hard requirements when scoring):\n{hiring_manager_notes}"
    system = [{"type": "text", "text": SCREEN_SYSTEM + f"\n\nJOB DESCRIPTION:\n{combined_jd}",
               "cache_control": {"type": "ephemeral"}}]
    response = client.messages.create(
        model=MODEL,
        max_tokens=400,
        system=system,
        messages=[{"role": "user", "content": f"CV:\n{cv_text}"}]
    )
    return parse_json(response.content[0].text)


def generate_pitch(jd_text: str, cv_text: str, name: str) -> dict:
    system = [{"type": "text", "text": PITCH_SYSTEM + f"\n\nJOB DESCRIPTION:\n{jd_text}",
               "cache_control": {"type": "ephemeral"}}]
    response = client.messages.create(
        model=MODEL,
        max_tokens=300,
        system=system,
        messages=[{"role": "user", "content": f"Candidate: {name}\n\nCV:\n{cv_text}"}]
    )
    return parse_json(response.content[0].text)


def extract_contacts_and_strip_pii(raw_text: str) -> dict:
    """Extract email/phone and return a PII-stripped version of the CV text."""
    email_match = re.search(r'[\w.+\-]+@[\w\-]+\.[\w.]+', raw_text)
    phone_match = re.search(r'[\+]?[\d][\d\s\-\(\)\.]{7,15}[\d]', raw_text)

    resp = client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=4000,
        messages=[{"role": "user", "content": (
            "Remove from this CV: dates of birth, home street addresses, postal/zip codes, "
            "national ID numbers, passport numbers, HKID numbers, and any government-issued identifiers. "
            "Keep all professional content: email addresses, phone numbers, LinkedIn URLs, work history, "
            "education institutions, degrees, skills, achievements, and certifications. "
            "Return ONLY the cleaned CV text with no commentary.\n\nCV:\n" + raw_text[:6000]
        )}]
    )
    return {
        "email":   email_match.group(0) if email_match else None,
        "phone":   phone_match.group(0).strip() if phone_match else None,
        "cv_text": resp.content[0].text.strip(),
    }


PROFILE_SYSTEM = """Extract a structured profile from this CV. Return ONLY valid JSON:
{
  "seniority_label": "one of: Analyst | Specialist | Manager | Senior Manager | Director | VP | C-Suite | Board",
  "role_family": "one of: Finance | Technology | Operations | Sales | Marketing | HR | Legal | General Management | Other",
  "years_experience": <integer — total professional years>,
  "industries": ["<industry1>", "<industry2>"],
  "location": "<City, Country or Region>",
  "availability": "one of: immediate | 1 month | 2-3 months | 3+ months | unknown"
}"""


def extract_profile(cv_text: str) -> dict:
    """Lightweight profile extraction — seniority, role family, experience, industries, location, availability."""
    try:
        response = client.messages.create(
            model="claude-haiku-4-5",
            max_tokens=250,
            messages=[{"role": "user", "content": f"CV:\n{cv_text[:3000]}\n\n{PROFILE_SYSTEM}"}]
        )
        return parse_json(response.content[0].text)
    except Exception:
        return {}


def extract_text_from_file(file_bytes: bytes, filename: str) -> str:
    ext = filename.lower().split(".")[-1]
    if ext == "pdf":
        import pdfplumber, io
        with pdfplumber.open(io.BytesIO(file_bytes)) as pdf:
            return "\n".join(p.extract_text() or "" for p in pdf.pages)
    elif ext in ("docx", "doc"):
        import docx, io
        doc = docx.Document(io.BytesIO(file_bytes))
        return "\n".join(p.text for p in doc.paragraphs)
    else:
        return file_bytes.decode("utf-8", errors="ignore")
