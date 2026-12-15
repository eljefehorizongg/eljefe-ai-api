import os
import uuid
import json
import stripe
from concurrent.futures import ThreadPoolExecutor, as_completed
from flask import Flask, request, jsonify
from flask_cors import CORS
from dotenv import load_dotenv
from supabase import create_client, Client
import threading
from screening import screen_cv, generate_pitch, extract_text_from_file, extract_contacts_and_strip_pii, extract_profile

load_dotenv()

app = Flask(__name__)
CORS(app, resources={r"/api/*": {"origins": "*"}})

stripe.api_key = os.getenv("STRIPE_SECRET_KEY")
supabase: Client = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SECRET_KEY"))


@app.errorhandler(ValueError)
def handle_auth_error(e):
    return jsonify({"error": str(e)}), 401

@app.before_request
def refresh_supabase():
    global supabase
    supabase = create_client(os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SECRET_KEY"))

CREDIT_COSTS = {"screen": 1, "screen_page": 5, "market_map": 2, "hiring_manager": 1, "share": 5}

# ── Market Map job store (in-memory + Supabase-backed for restart resilience) ──
_mm_jobs = {}  # job_id -> {status, log, results, error}  (fast-path cache)

def _mm_persist(job_id: str) -> None:
    """Write current in-memory job state to Supabase market_map_jobs table."""
    from datetime import datetime, timezone
    job = _mm_jobs.get(job_id)
    if not job:
        return
    try:
        supabase.table("market_map_jobs").upsert({
            "id": job_id,
            "status": job.get("status", "running"),
            "log": job.get("log", []),
            "results": job.get("results"),
            "error": job.get("error"),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception:
        pass  # in-memory is authoritative while process is alive

_RECRUITER_PHRASES = [
    "our client", "confidential client", "leading recruitment", "talent acquisition partner",
    "staffing agency", "placement agency", "executive search firm", "on behalf of our client",
    "retained search", "our client is", "working with a leading",
]

def _is_recruiter_posting(title: str, company: str, snippet: str) -> bool:
    combined = f"{title} {company} {snippet}".lower()
    return any(p in combined for p in _RECRUITER_PHRASES)


def _persist_market_map(job_id: str, results: list, candidate_name: str,
                        candidate_id: str, user_id: str) -> None:
    """Store results to Supabase, fire in-app notification, send email."""
    import requests as _req
    from datetime import datetime, timezone

    app_url = os.environ.get("FRONTEND_URL", "https://eljefe.tech")

    # 1. Persist results on candidate row
    if candidate_id:
        try:
            supabase.table("candidates").update({
                "market_map_results": results,
                "market_map_updated_at": datetime.now(timezone.utc).isoformat(),
            }).eq("id", candidate_id).execute()
        except Exception:
            pass

    if not user_id:
        return

    count = len(results)
    top = results[0] if results else None

    # 2. In-app notification
    try:
        supabase.table("notifications").insert({
            "user_id": user_id,
            "type": "market_map_complete",
            "title": f"Market map ready — {candidate_name}",
            "body": (f"{count} roles found · Top: {top['company']} ({top['fit_score']}%)" if top
                     else "No direct employer postings found"),
            "candidate_id": candidate_id or None,
            "payload": {"job_id": job_id, "count": count},
        }).execute()
    except Exception:
        pass

    # 3. Email via Resend
    resend_key = os.environ.get("RESEND_API_KEY", "")
    if not resend_key:
        return
    try:
        user_resp = supabase.auth.admin.get_user_by_id(user_id)
        user_email = user_resp.user.email if user_resp and user_resp.user else None
        if not user_email:
            return

        # Try to get/create a share token for a nicer link
        share_url = f"{app_url}/project"
        if candidate_id:
            try:
                token = str(uuid.uuid4()).replace("-", "")
                supabase.table("candidates").update({"market_map_share_token": token}).eq("id", candidate_id).execute()
                share_url = f"{app_url}/market-map/{token}"
            except Exception:
                share_url = f"{app_url}/project"

        rows_html = "".join(
            f"""<tr style="border-bottom:1px solid #1e293b">
              <td style="padding:10px 12px;color:#e2e8f0;font-size:13px">{j['company']}</td>
              <td style="padding:10px 12px;color:#94a3b8;font-size:13px">{j['role']}</td>
              <td style="padding:10px 12px;text-align:center">
                <span style="background:{'#166534' if j['fit_score']>=70 else '#713f12' if j['fit_score']>=45 else '#3b1f1f'};
                      color:{'#4ade80' if j['fit_score']>=70 else '#fbbf24' if j['fit_score']>=45 else '#f87171'};
                      padding:2px 8px;border-radius:9999px;font-size:11px;font-weight:700">{j['fit_score']}%</span>
              </td>
              <td style="padding:10px 12px">
                <a href="{j['url']}" style="color:#81e4c4;font-size:12px;text-decoration:none">View →</a>
              </td>
            </tr>"""
            for j in results
        ) if results else "<tr><td colspan='4' style='padding:16px;color:#475569;text-align:center'>No direct employer postings found</td></tr>"

        html = f"""
<div style="font-family:-apple-system,sans-serif;background:#0d0d0d;color:#e2e8f0;padding:32px;max-width:580px;margin:0 auto;border-radius:12px">
  <img src="https://eljefe.tech/logo.png" alt="El Jefe" style="height:24px;margin-bottom:20px;display:block" />
  <h1 style="font-size:20px;font-weight:700;margin:0 0 4px">🗺 Market Map Ready</h1>
  <p style="margin:0 0 20px;color:#64748b;font-size:14px">{candidate_name} · {count} role{'' if count==1 else 's'} found</p>
  <table style="width:100%;border-collapse:collapse;background:#111111;border:1px solid #1e293b;border-radius:10px;overflow:hidden">
    <thead>
      <tr style="background:#0d0d0d;border-bottom:1px solid #1e293b">
        <th style="padding:10px 12px;text-align:left;font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:0.5px">Company</th>
        <th style="padding:10px 12px;text-align:left;font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:0.5px">Role</th>
        <th style="padding:10px 12px;text-align:center;font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:0.5px">Fit</th>
        <th style="padding:10px 12px;font-size:11px;color:#64748b;text-transform:uppercase;letter-spacing:0.5px"></th>
      </tr>
    </thead>
    <tbody>{rows_html}</tbody>
  </table>
  <div style="margin-top:24px">
    <a href="{share_url}" style="display:inline-block;background:#81e4c4;color:#0d0d0d;padding:12px 24px;border-radius:8px;font-weight:700;font-size:13px;text-decoration:none">View market map →</a>
  </div>
</div>"""

        _req.post("https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
            json={"from": "El Jefe AI <noreply@eljefe.ai>",
                  "to": [user_email],
                  "subject": f"🗺 Market map ready — {candidate_name} ({count} roles)",
                  "html": html},
            timeout=10,
        )
    except Exception:
        pass


def _run_market_map(job_id: str, cv_text: str, candidate_name: str,
                    linkedin_url: str = "", user_id: str = "", candidate_id: str = ""):
    _persist_steps = [0]  # track log lines since last persist

    def log(msg):
        _mm_jobs[job_id]["log"].append(msg)
        _persist_steps[0] += 1
        if _persist_steps[0] >= 3:  # persist every 3 log lines
            _persist_steps[0] = 0
            _mm_persist(job_id)

    try:
        import anthropic as _ant
        import requests as req

        client = _ant.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))

        # If cv_text is thin and we have a LinkedIn URL, enrich from DDGS LinkedIn snippets
        if len(cv_text) < 300 and linkedin_url:
            try:
                from duckduckgo_search import DDGS
                log("Fetching LinkedIn profile details…")
                with DDGS() as ddgs:
                    results = list(ddgs.text(linkedin_url, max_results=3))
                    if not results:
                        results = list(ddgs.text(f'site:linkedin.com/in "{candidate_name}"', max_results=3))
                    snippets = " ".join(r.get("body", "") for r in results)
                    if snippets:
                        cv_text = f"{cv_text}\n\nLinkedIn profile details:\n{snippets[:2000]}"
                        log("Profile enriched from LinkedIn.")
            except Exception:
                pass

        log("Analysing candidate profile…")
        extract_resp = client.messages.create(
            model="claude-haiku-5-5",
            max_tokens=400,
            system="Extract job search terms from a CV. Respond ONLY as valid JSON.",
            messages=[{"role": "user", "content":
                f'From this CV extract:\n'
                f'- 3 job title variants to search (most specific first)\n'
                f'- primary city + country location\n'
                f'- main industry\n'
                f'- 3 key technical skills or tools that would appear in job ads (e.g. "Salesforce", "Python", "Microsoft Intune")\n\n'
                f'CV:\n{cv_text[:3000]}\n\n'
                f'JSON: {{"titles":["..."],"location":"...","industry":"...","skills":["...","...","..."]}}'
            }],
        )
        try:
            search_data = json.loads(extract_resp.content[0].text)
        except Exception:
            search_data = {"titles": [candidate_name], "location": "", "industry": "", "skills": []}

        titles = (search_data.get("titles") or [candidate_name])[:3]
        location = search_data.get("location", "")
        skills = (search_data.get("skills") or [])[:3]
        log(f"Searching for: {', '.join(titles)}" + (f" · Skills: {', '.join(skills)}" if skills else ""))

        raw_jobs = []
        seen_urls = set()
        import time as _time

        def _add_job(title: str, url: str, snippet: str, source: str) -> None:
            if url and url not in seen_urls:
                seen_urls.add(url)
                raw_jobs.append({"title": title, "url": url, "snippet": snippet, "source": source})

        adzuna_id  = os.environ.get("ADZUNA_APP_ID", "")
        adzuna_key = os.environ.get("ADZUNA_APP_KEY", "")

        def _adzuna(keywords: str, loc: str = "", n: int = 10) -> list:
            """Adzuna Jobs API — official, works from cloud IPs, free tier 250/day."""
            if not adzuna_id or not adzuna_key:
                return []
            try:
                import requests as _r2
                # Adzuna country: au for Australia, gb for UK, us for US
                country = "au"
                if loc and any(x in loc.lower() for x in ["uk","united kingdom","london","manchester","birmingham","sydney"]):
                    country = "gb" if any(x in loc.lower() for x in ["uk","united kingdom","london","manchester","birmingham"]) else "au"
                resp = _r2.get(
                    f"https://api.adzuna.com/v1/api/jobs/{country}/search/1",
                    params={"app_id": adzuna_id, "app_key": adzuna_key,
                            "results_per_page": n, "what": keywords,
                            "where": loc or "", "sort_by": "date",
                            "content-type": "application/json"},
                    timeout=12,
                )
                if resp.status_code != 200:
                    log(f"Adzuna {country}: HTTP {resp.status_code}")
                    return []
                items = resp.json().get("results") or []
                return [{"title": i.get("title", ""),
                         "url": i.get("redirect_url", ""),
                         "snippet": (i.get("description") or "")[:300],
                         "source": "adzuna"} for i in items if i.get("redirect_url")]
            except Exception as ex:
                log(f"Adzuna error: {ex}")
                return []

        def _seek_api(keywords: str, loc: str = "", n: int = 10) -> list:
            """SEEK search — may be blocked on cloud IPs; used as secondary source."""
            try:
                import requests as _r2
                resp = _r2.get(
                    "https://www.seek.com.au/api/chalice-search/v4/search",
                    params={"keywords": keywords, "where": loc or "All Australia",
                            "pageSize": n, "sortMode": "ListedDate"},
                    headers={
                        "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
                        "Accept": "application/json, text/plain, */*",
                        "Referer": "https://www.seek.com.au/",
                        "Accept-Language": "en-AU,en;q=0.9",
                    },
                    timeout=10,
                )
                if resp.status_code != 200:
                    log(f"SEEK: HTTP {resp.status_code}")
                    return []
                items = resp.json().get("data") or []
                log(f"SEEK returned {len(items)} listings.")
                return [{"title": i.get("title", ""),
                         "url": f"https://www.seek.com.au/job/{i.get('id','')}",
                         "snippet": i.get("teaser", "")[:300],
                         "source": "seek"} for i in items if i.get("id")]
            except Exception as ex:
                log(f"SEEK error: {ex}")
                return []

        # Pass 1: Adzuna (primary — works reliably from cloud)
        if adzuna_id and adzuna_key:
            log("Searching Adzuna…")
            for title in titles[:2]:
                for j in _adzuna(title, location, 10):
                    _add_job(j["title"], j["url"], j["snippet"], j["source"])
                _time.sleep(0.3)
            if skills:
                for j in _adzuna(f"{titles[0]} {skills[0]}", location, 8):
                    _add_job(j["title"], j["url"], j["snippet"], j["source"])
            log(f"Adzuna found {len(raw_jobs)} listings so far.")
        else:
            log("No Adzuna API key — add ADZUNA_APP_ID + ADZUNA_APP_KEY in Railway env.")

        # Pass 2: SEEK (secondary — may be blocked on cloud IPs)
        seek_before = len(raw_jobs)
        for title in titles[:2]:
            for j in _seek_api(title, location, 8):
                _add_job(j["title"], j["url"], j["snippet"], j["source"])
            _time.sleep(0.3)
        if skills:
            for j in _seek_api(f"{titles[0]} {' '.join(skills[:2])}", location, 8):
                _add_job(j["title"], j["url"], j["snippet"], j["source"])
        log(f"SEEK added {len(raw_jobs) - seek_before} unique listings.")

        # Pass 3: DDG fallback (Indeed, Jora, etc.)
        try:
            from duckduckgo_search import DDGS
            JOB_BOARD_DOMAINS = ["indeed.com", "jora.com", "adzuna.com", "glassdoor.com", "careers."]
            with DDGS() as ddgs:
                skill_hint = skills[0] if skills else ""
                q = f'{titles[0]} {skill_hint} {location} jobs site:indeed.com OR site:jora.com'
                ddg_before = len(raw_jobs)
                for r in ddgs.text(q, max_results=6):
                    url = r.get("href") or r.get("url", "")
                    if url and any(x in url for x in JOB_BOARD_DOMAINS):
                        _add_job(r.get("title", ""), url,
                                 r.get("body") or r.get("description", ""), "web")
                log(f"DDG added {len(raw_jobs) - ddg_before} listings.")
        except Exception as ex:
            log(f"DDG fallback: {ex}")

        log(f"Found {len(raw_jobs)} raw listings from search.")
        filtered = [j for j in raw_jobs if not _is_recruiter_posting(j["title"], "", j["snippet"])]
        log(f"{len(filtered)} after recruiter filter. Reading job ads…")

        # If the recruiter filter removed everything, fall back to raw results so we always have something to score
        if not filtered and raw_jobs:
            log("All results flagged as agency — using raw results, Claude will filter.")
            filtered = raw_jobs[:10]

        if not filtered:
            _mm_jobs[job_id].update({"status": "done", "results": []})
            log("No listings found — DuckDuckGo may be rate-limiting. Try again in a few minutes.")
            _mm_persist(job_id)
            _persist_market_map(job_id, [], candidate_name, candidate_id, user_id)
            return

        # Fetch full JD from each job ad page — same approach as El Jefe Pro
        import requests as _req
        from bs4 import BeautifulSoup as _BS

        def _fetch_jd(url: str) -> str:
            try:
                resp = _req.get(url, timeout=8, headers={
                    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
                })
                if resp.status_code != 200:
                    return ""
                soup = _BS(resp.text, "lxml")
                for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
                    tag.decompose()
                # Try common job description containers
                for sel in [
                    "[data-automation='jobDescription']",  # SEEK
                    ".jobsearch-jobDescriptionText",        # Indeed
                    "[class*='jobDescription']",
                    "[class*='job-description']",
                    "[id*='job-description']",
                    "article", "main",
                ]:
                    el = soup.select_one(sel)
                    if el:
                        text = el.get_text(separator="\n", strip=True)
                        if len(text) > 200:
                            return text[:3000]
                return soup.get_text(separator="\n", strip=True)[:2000]
            except Exception:
                return ""

        # Fetch JDs for top 15 listings (cap to keep scan time reasonable)
        candidates_to_score = filtered[:15]
        for i, j in enumerate(candidates_to_score):
            jd = _fetch_jd(j["url"])
            j["jd"] = jd if jd else j["snippet"]
            if (i + 1) % 3 == 0:
                log(f"Read {i + 1}/{len(candidates_to_score)} job ads…")
            _time.sleep(0.3)

        log("Scoring against candidate profile…")

        jobs_text = "\n\n".join(
            f"JOB {i+1}:\nTitle: {j['title']}\nURL: {j['url']}\nJob Description:\n{j['jd'][:1500]}"
            for i, j in enumerate(candidates_to_score)
        )

        score_resp = client.messages.create(
            model="claude-haiku-5-5",
            max_tokens=2000,
            system=[{"type": "text",
                      "text": (
                          "You are a senior recruiter scoring job fit. "
                          "You read the full job description and the candidate's CV and assess genuine fit.\n\n"
                          f"Candidate CV:\n\n{cv_text[:4000]}"
                      ),
                      "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content":
                f'Read each job description carefully and score how well this candidate fits (0-100). '
                f'Extract the hiring company name, a clean role title, and salary band (e.g. "$90k–$110k", "$120k + super", "Competitive", or null if not stated) from each JD. '
                f'If a listing is clearly a recruitment agency posting (not a direct employer), set fit_score to 0.\n\n'
                f'{jobs_text}\n\n'
                f'Respond ONLY as JSON array: '
                f'[{{"index":1,"company":"...","role":"...","salary":"$90k–$110k","fit_score":85,"reason":"one specific sentence on why they fit or gap"}}]'
            }],
        )

        try:
            scored = json.loads(score_resp.content[0].text)
        except Exception:
            scored = []

        results = []
        for s in scored:
            idx = s.get("index", 0) - 1
            if 0 <= idx < len(candidates_to_score):
                j = candidates_to_score[idx]
                results.append({
                    "company": s.get("company", ""),
                    "role": s.get("role") or j["title"],
                    "fit_score": s.get("fit_score", 0),
                    "reason": s.get("reason", ""),
                    "salary": s.get("salary") or None,
                    "url": j["url"],
                    "source": j["source"],
                })

        results.sort(key=lambda x: x["fit_score"], reverse=True)
        final = [r for r in results if r["fit_score"] > 0][:10]
        _mm_jobs[job_id].update({"status": "done", "results": final})
        log(f"Done — {len(final)} roles ranked.")
        _mm_persist(job_id)  # ensure final state is in Supabase before notification
        _persist_market_map(job_id, final, candidate_name, candidate_id, user_id)

    except Exception as e:
        _mm_jobs[job_id]["log"].append(f"Error: {e}")
        _mm_jobs[job_id].update({"status": "error", "error": str(e)})
        _mm_persist(job_id)

# ───────────────────────────────────────────────────────────────────────────

CREDIT_PACKS = {
    "starter": {"credits": 100, "price_cents": 2900,  "price_id": "price_1UfIFLH97w3XO1gYcCfVwpAX"},
    "pro":     {"credits": 300, "price_cents": 6900,  "price_id": "price_1UfIFpH97w3XO1gYBMSOetaf"},
    "power":   {"credits": 600, "price_cents": 11900, "price_id": "price_1UfIGAH97w3XO1gYgAQVF7ff"},
}

SUBSCRIPTION_PLANS = {
    "solo":   {"credits": 500,  "price_cents": 4900,  "price_id": "price_1UfIJgH97w3XO1gYpOgRVWHk"},
    "team":   {"credits": 1500, "price_cents": 9900,  "price_id": "price_1UfIKCH97w3XO1gYGmQIvavz"},
    "agency": {"credits": 5000, "price_cents": 24900, "price_id": "price_1UfIKYH97w3XO1gYqotYk5lM"},
}


def get_user(req) -> str:
    token = req.headers.get("Authorization", "").replace("Bearer ", "").strip()
    if not token:
        raise ValueError("Missing token")
    try:
        user = supabase.auth.get_user(token)
        if not user or not user.user:
            raise ValueError("Invalid token")
        return user.user.id
    except Exception as e:
        raise ValueError(f"Auth failed: {e}")


def deduct_credit(user_id: str, action: str = "screen") -> bool:
    cost = CREDIT_COSTS.get(action, 1)
    profile = supabase.table("profiles").select("credits").eq("id", user_id).single().execute()
    current = profile.data["credits"]
    if current < cost:
        return False
    supabase.table("profiles").update({"credits": current - cost}).eq("id", user_id).execute()
    supabase.table("credit_transactions").insert({
        "user_id": user_id, "amount": -cost,
        "type": "usage", "description": f"{action} credit deducted"
    }).execute()
    return True


def log_event(user_id, event_type, person_id=None, candidate_id=None, project_id=None, outcome=None, notes=None, metadata=None):
    """Write to candidate_events — never raises, never blocks the caller."""
    try:
        row = {"user_id": user_id, "event_type": event_type}
        if person_id:   row["person_id"]   = person_id
        if candidate_id: row["candidate_id"] = candidate_id
        if project_id:  row["project_id"]  = project_id
        if outcome:     row["outcome"]     = outcome
        if notes:       row["notes"]       = notes
        if metadata:    row["metadata"]    = metadata
        supabase.table("candidate_events").insert(row).execute()
    except Exception:
        pass


def _upsert_talent_pool(user_id, name, cv_text, skills, pii_result, linkedin_url, candidate_id, project_id):
    """Background: extract profile, upsert talent_pool, link person_id to candidate, log event."""
    try:
        profile = extract_profile(cv_text)
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        tp_row = {
            "user_id": user_id, "name": name,
            "cv_text": cv_text, "extracted_role": profile.get("seniority_label", ""),
            "extracted_skills": skills,
            "email": pii_result.get("email"), "phone": pii_result.get("phone"),
            "linkedin_url": linkedin_url,
            "seniority_label": profile.get("seniority_label"),
            "role_family": profile.get("role_family"),
            "years_experience": profile.get("years_experience"),
            "industries": profile.get("industries", []),
            "location": profile.get("location"),
            "availability": profile.get("availability"),
            "last_screened_at": now, "updated_at": now,
        }
        # Remove None values so we don't overwrite existing data with null
        tp_row = {k: v for k, v in tp_row.items() if v is not None}
        existing = supabase.table("talent_pool").select("id").eq("user_id", user_id).ilike("name", name).execute()
        if existing.data:
            person_id = existing.data[0]["id"]
            supabase.table("talent_pool").update(tp_row).eq("id", person_id).execute()
        else:
            res = supabase.table("talent_pool").insert(tp_row).execute()
            person_id = res.data[0]["id"]
        supabase.table("candidates").update({"person_id": person_id}).eq("id", candidate_id).execute()
        log_event(user_id, "screened", person_id=person_id, candidate_id=candidate_id, project_id=project_id)
    except Exception:
        pass


def _score_pool_for_project(user_id, project_id, jd_text, hiring_manager_notes=""):
    """Background: score all talent pool entries against a new project, insert A/B matches."""
    try:
        pool = supabase.table("talent_pool").select("id, name, cv_text")\
            .eq("user_id", user_id).execute()
        entries = [e for e in (pool.data or []) if e.get("cv_text") and len(e["cv_text"]) > 100]
        if not entries:
            return
        from datetime import datetime, timezone
        now = datetime.now(timezone.utc).isoformat()
        inserted = 0
        for entry in entries[:100]:
            try:
                result = screen_cv(jd_text, entry["cv_text"], hiring_manager_notes=hiring_manager_notes)
                if result.get("grade") not in ("A", "B"):
                    continue
                existing = supabase.table("candidates").select("id")\
                    .eq("project_id", project_id).eq("person_id", entry["id"]).execute()
                if existing.data:
                    continue
                row = {
                    "project_id": project_id, "user_id": user_id,
                    "name": result.get("name", entry["name"]),
                    "source": "pool_auto", "cv_text": entry["cv_text"],
                    "score": result.get("score"), "grade": result.get("grade"),
                    "assessment": result.get("assessment"), "gap_note": result.get("gap_note"),
                    "skills": result.get("skills", []),
                    "person_id": entry["id"],
                    "last_activity_at": now, "last_activity_label": "Auto-matched from your talent pool",
                }
                cand = supabase.table("candidates").insert(row).execute()
                log_event(user_id, "pool_auto_matched", person_id=entry["id"], candidate_id=cand.data[0]["id"], project_id=project_id)
                inserted += 1
            except Exception:
                continue
        if inserted > 0:
            proj = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
            supabase.table("projects").update({"candidate_count": (proj.data.get("candidate_count") or 0) + inserted}).eq("id", project_id).execute()
    except Exception:
        pass


# --- Projects ---

@app.route("/api/projects", methods=["GET"])
def list_projects():
    user_id = get_user(request)
    res = supabase.table("projects").select("*").eq("user_id", user_id).order("created_at", desc=True).execute()
    projects = res.data

    if projects:
        try:
            project_ids = [p["id"] for p in projects]
            grade_rows = supabase.table("candidates").select("project_id, grade") \
                .in_("project_id", project_ids).execute()
            grade_map: dict = {}
            for row in grade_rows.data or []:
                pid = row.get("project_id")
                g = (row.get("grade") or "C").upper()
                if pid not in grade_map:
                    grade_map[pid] = {"A": 0, "B": 0, "C": 0}
                if g in grade_map[pid]:
                    grade_map[pid][g] += 1
            for p in projects:
                p["grade_counts"] = grade_map.get(p["id"], {"A": 0, "B": 0, "C": 0})
        except Exception as e:
            app.logger.error(f"grade_counts aggregation failed: {e}")
            for p in projects:
                p.setdefault("grade_counts", {"A": 0, "B": 0, "C": 0})

    return jsonify(projects)


@app.route("/api/projects/<project_id>/suggestions", methods=["GET"])
def get_project_suggestions(project_id):
    user_id = get_user(request)
    current = supabase.table("projects").select("jd_text")\
        .eq("id", project_id).eq("user_id", user_id).single().execute()
    if not current.data or not current.data.get("jd_text"):
        return jsonify([])
    current_jd = current.data["jd_text"][:600]

    others = supabase.table("projects").select("id, title, jd_text")\
        .eq("user_id", user_id).neq("id", project_id).execute()
    other_projects = [p for p in (others.data or []) if p.get("jd_text")]
    if not other_projects:
        return jsonify([])

    from screening import client as ai_client, MODEL
    import json as _json

    project_lines = "\n".join(
        f'{p["id"]}|{p["title"]}|{p["jd_text"][:200]}' for p in other_projects
    )
    try:
        resp = ai_client.messages.create(
            model=MODEL, max_tokens=200,
            system="Return ONLY a JSON array of project IDs (strings) for roles similar to the target — same function and seniority. Return [] if none match.",
            messages=[{"role": "user", "content": f"TARGET:\n{current_jd}\n\nOTHERS (id|title|jd_snippet):\n{project_lines}"}]
        )
        text = resp.content[0].text
        similar_ids = _json.loads(text[text.find("["):text.rfind("]") + 1])
    except Exception:
        return jsonify([])

    if not similar_ids:
        return jsonify([])

    existing = supabase.table("candidates").select("name").eq("project_id", project_id).execute()
    existing_names = {c["name"].lower() for c in (existing.data or [])}

    sug = supabase.table("candidates")\
        .select("id, name, score, grade, assessment, project_id, projects(title)")\
        .in_("project_id", similar_ids)\
        .in_("grade", ["A", "B"])\
        .eq("user_id", user_id)\
        .order("score", desc=True)\
        .limit(8).execute()

    result = []
    for c in sug.data or []:
        if c["name"].lower() not in existing_names:
            result.append({
                "id": c["id"], "name": c["name"], "score": c["score"],
                "grade": c["grade"], "assessment": c["assessment"],
                "from_project": (c.get("projects") or {}).get("title", ""),
            })
    return jsonify(result[:5])


@app.route("/api/projects/<project_id>/rescreen/<candidate_id>", methods=["POST"])
def rescreen_suggestion(project_id, candidate_id):
    user_id = get_user(request)
    try:
        src = supabase.table("candidates").select("name, assessment, gap_note, skills, cv_text")\
            .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    except Exception:
        return jsonify({"error": "Not found"}), 404
    if not src.data:
        return jsonify({"error": "Not found"}), 404

    if not deduct_credit(user_id, "screen"):
        return jsonify({"error": "Insufficient credits"}), 402

    try:
        project = supabase.table("projects").select("jd_text")\
            .eq("id", project_id).eq("user_id", user_id).single().execute()
    except Exception:
        return jsonify({"error": "Project not found"}), 404
    if not project.data or not project.data.get("jd_text"):
        return jsonify({"error": "Project not found"}), 404

    c = src.data
    if c.get("cv_text") and len(c["cv_text"]) > 200:
        mini_cv = c["cv_text"]
    else:
        mini_cv = f"Name: {c['name']}\n"
        if c.get("assessment"): mini_cv += f"Profile: {c['assessment']}\n"
        if c.get("skills"):     mini_cv += f"Skills: {', '.join(c['skills'])}\n"
        if c.get("gap_note"):   mini_cv += f"Note: {c['gap_note']}\n"

    from screening import screen_cv
    result = screen_cv(project.data["jd_text"], mini_cv)

    now = datetime.now(timezone.utc).isoformat()
    row = {
        "project_id": project_id, "user_id": user_id,
        "name": result.get("name", c["name"]), "source": "re-screened",
        "score": result.get("score"), "grade": result.get("grade"),
        "assessment": result.get("assessment"), "gap_note": result.get("gap_note"),
        "skills": result.get("skills", []),
        "last_activity_at": now, "last_activity_label": "Re-screened for this role",
    }
    candidate = supabase.table("candidates").insert(row).execute()
    proj = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
    supabase.table("projects").update({"candidate_count": (proj.data.get("candidate_count") or 0) + 1}).eq("id", project_id).execute()
    return jsonify(candidate.data[0]), 201


@app.route("/api/stats", methods=["GET"])
def get_stats():
    user_id = get_user(request)
    from datetime import datetime, timedelta, timezone
    week_ago = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    top = supabase.table("candidates")\
        .select("name, score, projects(title)")\
        .eq("user_id", user_id)\
        .gte("created_at", week_ago)\
        .order("score", desc=True)\
        .limit(1)\
        .execute()
    if top.data:
        c = top.data[0]
        return jsonify({
            "top_candidate": {
                "name": c["name"],
                "score": c["score"],
                "project": (c.get("projects") or {}).get("title", ""),
            }
        })
    return jsonify({"top_candidate": None})


@app.route("/api/who-to-call", methods=["GET"])
def who_to_call():
    user_id = get_user(request)
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    sixty_days_ago  = (now - timedelta(days=60)).isoformat()
    ninety_days_ago = (now - timedelta(days=90)).isoformat()
    result = {"re_engage": [], "follow_up": [], "check_in": []}

    # --- Re-engage: A/B, never contacted, screened 60+ days ago ---
    re_raw = supabase.table("candidates")\
        .select("id, name, score, grade, project_id, created_at, projects(title)")\
        .eq("user_id", user_id).in_("grade", ["A", "B"])\
        .is_("contacted_at", "null").lt("created_at", sixty_days_ago)\
        .order("score", desc=True).limit(15).execute()
    seen = set()
    for c in (re_raw.data or []):
        if len(result["re_engage"]) >= 4: break
        key = c["name"].lower().strip()
        if key in seen: continue
        seen.add(key)
        days = (now - datetime.fromisoformat(c["created_at"].replace("Z", "+00:00"))).days
        result["re_engage"].append({
            "candidate_id": c["id"], "name": c["name"],
            "score": c.get("score"), "grade": c.get("grade"),
            "project_id": c["project_id"],
            "project_title": (c.get("projects") or {}).get("title", ""),
            "reason": f"Screened {days} days ago — never contacted",
            "days": days,
        })

    # --- Follow up: HM said Interested, no outreach after ---
    hm_events = supabase.table("candidate_events")\
        .select("candidate_id, project_id, created_at")\
        .eq("user_id", user_id).eq("event_type", "hm_interested")\
        .order("created_at", desc=True).limit(20).execute()
    cids = list({e["candidate_id"] for e in (hm_events.data or []) if e.get("candidate_id")})
    if cids:
        fu_cands = supabase.table("candidates")\
            .select("id, name, score, grade, project_id, contacted_at, projects(title)")\
            .in_("id", cids[:20]).execute()
        cand_map = {c["id"]: c for c in (fu_cands.data or [])}
        seen_fu = set()
        for ev in (hm_events.data or []):
            if len(result["follow_up"]) >= 4: break
            cid = ev.get("candidate_id")
            cand = cand_map.get(cid)
            if not cand or cand["name"].lower() in seen_fu: continue
            seen_fu.add(cand["name"].lower())
            ev_at = datetime.fromisoformat(ev["created_at"].replace("Z", "+00:00"))
            ca = cand.get("contacted_at")
            if ca and datetime.fromisoformat(ca.replace("Z", "+00:00")) > ev_at: continue
            days = (now - ev_at).days
            result["follow_up"].append({
                "candidate_id": cid, "name": cand["name"],
                "score": cand.get("score"), "grade": cand.get("grade"),
                "project_id": cand["project_id"],
                "project_title": (cand.get("projects") or {}).get("title", ""),
                "reason": f"HM said Interested {days} days ago — no follow-up",
                "days": days,
            })

    # --- Check in: placed 90+ days ago ---
    placed = supabase.table("candidates")\
        .select("id, name, score, grade, project_id, contacted_at, projects(title)")\
        .eq("user_id", user_id).eq("contacted_type", "placed")\
        .lt("contacted_at", ninety_days_ago)\
        .order("contacted_at", desc=True).limit(10).execute()
    seen_ci = set()
    for c in (placed.data or []):
        if len(result["check_in"]) >= 3: break
        key = c["name"].lower().strip()
        if key in seen_ci: continue
        seen_ci.add(key)
        days = (now - datetime.fromisoformat(c["contacted_at"].replace("Z", "+00:00"))).days
        result["check_in"].append({
            "candidate_id": c["id"], "name": c["name"],
            "score": c.get("score"), "grade": c.get("grade"),
            "project_id": c["project_id"],
            "project_title": (c.get("projects") or {}).get("title", ""),
            "reason": f"Placed {days} days ago — worth a check-in",
            "days": days,
        })

    return jsonify(result)


@app.route("/api/candidates/<candidate_id>/inmail", methods=["POST"])
def draft_inmail(candidate_id):
    user_id = get_user(request)
    candidate = supabase.table("candidates").select("*, projects(title, jd_text, company_name, disclose_company)")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    if not candidate.data:
        return jsonify({"error": "Not found"}), 404

    signoff = os.environ.get("CONSULTANT_NAME", "Jeffrey")
    c       = candidate.data
    project = c.get("projects") or {}
    role_title      = project.get("title", "")
    jd              = (project.get("jd_text") or "")[:2500]
    company_name    = project.get("company_name") or ""
    disclose        = bool(project.get("disclose_company"))

    name  = c.get("name", "there")
    first = name.split()[0] if name else "there"

    candidate_ctx  = f"Name: {name}\n"
    if c.get("assessment"): candidate_ctx += f"Profile: {c['assessment']}\n"
    if c.get("skills"):     candidate_ctx += f"Skills: {', '.join(c['skills'])}\n"
    if c.get("gap_note"):   candidate_ctx += f"Note: {c['gap_note']}\n"

    if disclose and company_name:
        client_line = (
            f"I am currently working with {company_name}, who is {{one-line situation drawn from the JD}}.\n\n"
            "They are {{one or two sentences selling the company — culture, mission, growth, or market position, "
            "drawn from the JD or general knowledge of the company}}.\n\n"
        )
        client_rule = f"- The hiring company is {company_name}. Name it and briefly sell it (culture, mission, opportunity)."
    else:
        client_line = (
            "I am currently working with a {anonymised client descriptor e.g. 'Leading "
            "Technology Company in Singapore'}, who is {one-line situation drawn from the JD}.\n\n"
        )
        client_rule = "- DO NOT name the actual hiring client — describe it generically from the JD."

    from screening import client as ai_client
    resp = ai_client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=600,
        system=(
            f"You are {signoff}, a specialist recruiter. "
            "You write warm, professional LinkedIn InMails in a fixed house style. "
            "Never invent specific facts (companies, titles) you were not given — if a "
            "detail is unknown, refer to the candidate's background more generally."
        ),
        messages=[{"role": "user", "content": (
            "Write a LinkedIn InMail to this candidate, following THIS TEMPLATE structure "
            "exactly (keep the paragraph breaks and the fixed phrases):\n\n"
            f"Hi {first},\n\n"
            "Hope you are well!\n\n"
            + client_line +
            f"We're looking for a {role_title}, someone with {{two or three clauses describing "
            "the ideal capabilities, drawn from the job description}}.\n\n"
            "Your experience as {their background, drawn from the profile below} is a strong fit for what we need.\n\n"
            "Could this be interesting for you?\n\n"
            "If you'd like more information, please let me know a good time to connect for a short call.\n\n"
            "Looking forward to hearing from you!\n\n"
            "Best,\n"
            f"{signoff}\n\n"
            "RULES:\n"
            "- Keep the exact structure and the fixed phrases.\n"
            f"- {client_rule}\n"
            "- British English, no emojis, no subject line. Output only the message.\n\n"
            f"=== CANDIDATE ===\n{candidate_ctx}\n"
            f"=== ROLE ===\nTitle: {role_title}\nJob description:\n{jd}"
        )}],
    )
    return jsonify({"message": resp.content[0].text.strip()})


@app.route("/api/candidates/<candidate_id>/whatsapp", methods=["POST"])
def draft_whatsapp(candidate_id):
    user_id = get_user(request)
    candidate = supabase.table("candidates").select("*, projects(title, jd_text, company_name, disclose_company)")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    if not candidate.data:
        return jsonify({"error": "Not found"}), 404

    signoff = os.environ.get("CONSULTANT_NAME", "Jeffrey")
    c       = candidate.data
    project = c.get("projects") or {}
    role_title      = project.get("title", "")
    jd              = (project.get("jd_text") or "")[:1500]
    company_name    = project.get("company_name") or ""
    disclose        = bool(project.get("disclose_company"))

    name  = c.get("name", "there")
    first = name.split()[0] if name else "there"

    candidate_ctx  = f"Name: {name}\n"
    if c.get("assessment"): candidate_ctx += f"Profile: {c['assessment']}\n"
    if c.get("skills"):     candidate_ctx += f"Skills: {', '.join(c['skills'])}\n"

    company_instruction = (
        f"The role is at {company_name}. Mention the company name naturally."
        if (disclose and company_name) else
        "Do NOT name the hiring company — keep it anonymous."
    )

    from screening import client as ai_client
    resp = ai_client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=250,
        system=(
            f"You are {signoff}, a specialist recruiter. "
            "You write short, warm WhatsApp messages to candidates — casual and conversational, "
            "not formal. 3-4 lines maximum. No emojis unless it feels very natural. "
            "Never invent specific facts you were not given."
        ),
        messages=[{"role": "user", "content": (
            f"Write a WhatsApp message to {first} about a {role_title} role.\n\n"
            "Keep it to 3-4 short lines: greet them by first name, mention you came across their "
            "background and thought of them for a role, name the role type, ask if they're open to a "
            f"quick chat. Casual tone, British English, no subject line, no sign-off needed. {company_instruction}\n\n"
            f"=== CANDIDATE ===\n{candidate_ctx}\n"
            f"=== ROLE ===\nTitle: {role_title}\nJob description:\n{jd}"
        )}],
    )
    return jsonify({"message": resp.content[0].text.strip()})


@app.route("/api/candidates/<candidate_id>/email", methods=["POST"])
def draft_email(candidate_id):
    user_id = get_user(request)
    candidate = supabase.table("candidates").select("*, projects(title, jd_text, company_name, disclose_company)")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    if not candidate.data:
        return jsonify({"error": "Not found"}), 404
    signoff = os.environ.get("CONSULTANT_NAME", "Jeffrey")
    c = candidate.data
    project = c.get("projects") or {}
    role_title = project.get("title", "")
    jd = (project.get("jd_text") or "")[:1500]
    company_name = project.get("company_name") or ""
    disclose = bool(project.get("disclose_company"))
    name = c.get("name", "there")
    first = name.split()[0] if name else "there"
    candidate_ctx = f"Name: {name}\n"
    if c.get("assessment"): candidate_ctx += f"Profile: {c['assessment']}\n"
    if c.get("skills"):     candidate_ctx += f"Skills: {', '.join(c['skills'])}\n"
    company_instruction = (f"The role is at {company_name}. Mention the company name naturally." if (disclose and company_name) else "Do NOT name the hiring company.")
    # Fetch recruiter's email template if saved
    try:
        tmpl_res = supabase.table("user_templates").select("content")\
            .eq("user_id", user_id).eq("template_type", "email_outreach").single().execute()
        email_template = (tmpl_res.data or {}).get("content", "") if tmpl_res.data else ""
    except Exception:
        email_template = ""
    template_instruction = (
        f"\n\nMATCH THIS TEMPLATE STYLE EXACTLY (structure, tone, length, sign-off):\n{email_template[:1000]}"
        if email_template else ""
    )
    from screening import client as ai_client, parse_json as _parse_json
    resp = ai_client.messages.create(
        model="claude-haiku-4-5", max_tokens=500,
        system=f"You are {signoff}, a specialist recruiter. Return ONLY valid JSON with keys subject and body.",
        messages=[{"role": "user", "content": (
            f"Write a professional outreach email to {first} about a {role_title} role. "
            f"Subject: concise, under 10 words. Body: 3 short paragraphs, professional yet warm, British English. {company_instruction}"
            f"{template_instruction}\n\n"
            f"=== CANDIDATE ===\n{candidate_ctx}\n=== ROLE ===\nTitle: {role_title}\nJD:\n{jd}"
        )}],
    )
    result = _parse_json(resp.content[0].text)
    if isinstance(result, dict) and "subject" in result:
        return jsonify(result)
    return jsonify({"subject": f"An opportunity: {role_title}", "body": resp.content[0].text.strip()})


@app.route("/api/candidates/<candidate_id>/line", methods=["POST"])
def draft_line(candidate_id):
    user_id = get_user(request)
    candidate = supabase.table("candidates").select("*, projects(title, jd_text, company_name, disclose_company)")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    if not candidate.data:
        return jsonify({"error": "Not found"}), 404
    signoff = os.environ.get("CONSULTANT_NAME", "Jeffrey")
    c = candidate.data
    project = c.get("projects") or {}
    role_title = project.get("title", "")
    jd = (project.get("jd_text") or "")[:1000]
    company_name = project.get("company_name") or ""
    disclose = bool(project.get("disclose_company"))
    name = c.get("name", "there")
    first = name.split()[0] if name else "there"
    candidate_ctx = f"Name: {name}\n"
    if c.get("assessment"): candidate_ctx += f"Profile: {c['assessment']}\n"
    company_instruction = (f"The role is at {company_name}." if (disclose and company_name) else "Do NOT name the hiring company.")
    from screening import client as ai_client
    resp = ai_client.messages.create(
        model="claude-haiku-4-5", max_tokens=200,
        system=f"You are {signoff}, a recruiter. Write a short friendly Line message (popular in Asia). 2-3 lines max. Casual, warm.",
        messages=[{"role": "user", "content": (
            f"Write a Line message to {first} about a {role_title} role. Greet by first name, mention their background, ask if open to chat. {company_instruction}\n\n"
            f"=== CANDIDATE ===\n{candidate_ctx}\n=== ROLE ===\nTitle: {role_title}\nJD:\n{jd}"
        )}],
    )
    return jsonify({"message": resp.content[0].text.strip()})


@app.route("/api/candidates/<candidate_id>/mark-sent", methods=["POST"])
def mark_candidate_sent(candidate_id):
    user_id = get_user(request)
    contact_type = (request.json or {}).get("type", "inmail")
    from datetime import datetime, timezone
    # Fetch current stage so we only promote forward (never demote from interview/offer/placed)
    current = supabase.table("candidates").select("pipeline_stage")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    current_stage = (current.data or {}).get("pipeline_stage", "screening")
    promote = current_stage == "screening"
    label = "InMail sent" if contact_type == "inmail" else "WhatsApp sent"
    update = {
        "contacted_at":   datetime.now(timezone.utc).isoformat(),
        "contacted_type": contact_type,
        "last_activity_at": datetime.now(timezone.utc).isoformat(),
        "last_activity_label": label,
    }
    if promote:
        update["pipeline_stage"] = "contacted"
    supabase.table("candidates").update(update)\
        .eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True, "promoted": promote})


@app.route("/api/candidates/<candidate_id>", methods=["GET"])
def get_candidate(candidate_id):
    import re as _re
    if not _re.match(r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', candidate_id or "", _re.I):
        return jsonify({"error": f"Invalid candidate ID: {candidate_id}"}), 400
    try:
        user_id = get_user(request)
    except ValueError as e:
        return jsonify({"error": str(e)}), 401
    try:
        rows = supabase.table("candidates").select("*").eq("id", candidate_id).execute()
        data = rows.data[0] if rows.data else None
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    if not data:
        return jsonify({"error": "Not found"}), 404
    # Ownership: candidate's user_id matches, OR their project belongs to this user
    if data.get("user_id") == user_id:
        return jsonify(data)
    if data.get("project_id"):
        proj = supabase.table("projects").select("id").eq("id", data["project_id"]).eq("user_id", user_id).execute()
        if proj.data:
            return jsonify(data)
    return jsonify({"error": "Not found"}), 404


@app.route("/api/candidates/<candidate_id>/cross-projects", methods=["GET"])
def get_cross_projects(candidate_id):
    try:
        user_id = get_user(request)
    except ValueError as e:
        return jsonify({"error": str(e)}), 401
    try:
        base = supabase.table("candidates").select("email, linkedin_url").eq("id", candidate_id).execute()
        if not base.data:
            return jsonify([])
        email = (base.data[0].get("email") or "").strip().lower()
        linkedin = (base.data[0].get("linkedin_url") or "").strip()
        rows = supabase.table("candidates")\
            .select("id, name, score, grade, pipeline_stage, project_id, projects(id, title)")\
            .eq("user_id", user_id).neq("id", candidate_id).execute()
        results = []
        seen_projects = set()
        for r in (rows.data or []):
            r_email = (r.get("email") or "").strip().lower()
            r_linkedin = (r.get("linkedin_url") or "").strip()
            match = (email and r_email and email == r_email) or (linkedin and r_linkedin and linkedin == r_linkedin)
            if match and r.get("projects") and r["projects"]["id"] not in seen_projects:
                seen_projects.add(r["projects"]["id"])
                results.append({
                    "candidate_id": r["id"],
                    "project_id": r["projects"]["id"],
                    "project_title": r["projects"]["title"],
                    "pipeline_stage": r.get("pipeline_stage") or "screening",
                    "score": r.get("score"),
                    "grade": r.get("grade"),
                })
        return jsonify(results)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/candidates/<candidate_id>/feedback", methods=["PATCH"])
def update_candidate_feedback(candidate_id):
    user_id = get_user(request)
    data = request.json or {}
    from datetime import datetime, timezone
    supabase.table("candidates").update({
        "interview_feedback": data.get("feedback"),
        "last_activity_at": datetime.now(timezone.utc).isoformat(),
        "last_activity_label": "Interview feedback added",
    }).eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/candidates/<candidate_id>/notes", methods=["PATCH"])
def update_candidate_notes(candidate_id):
    """Legacy: replace entire notes string (kept for compatibility)."""
    user_id = get_user(request)
    data = request.json or {}
    from datetime import datetime, timezone
    supabase.table("candidates").update({
        "candidate_notes": data.get("notes"),
    }).eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/candidates/<candidate_id>/notes/entry", methods=["POST"])
def append_candidate_note(candidate_id):
    """Append a new timestamped note entry to the candidate_notes JSON array."""
    import json as _json
    from datetime import datetime, timezone
    try:
        user_id = get_user(request)
        text = ((request.json or {}).get("text") or "").strip()
        if not text:
            return jsonify({"error": "Note text required"}), 400
        rows = supabase.table("candidates").select("candidate_notes, user_id, project_id").eq("id", candidate_id).execute()
        c = rows.data[0] if rows.data else None
        if not c:
            return jsonify({"error": "Not found"}), 404
        # ownership check
        allowed = c.get("user_id") == user_id
        if not allowed and c.get("project_id"):
            proj = supabase.table("projects").select("id").eq("id", c["project_id"]).eq("user_id", user_id).execute()
            allowed = bool(proj.data)
        if not allowed:
            return jsonify({"error": "Not found"}), 404
        # parse existing notes
        existing = c.get("candidate_notes") or ""
        try:
            entries = _json.loads(existing) if existing else []
            if not isinstance(entries, list):
                entries = [{"text": existing, "created_at": ""}] if existing else []
        except Exception:
            entries = [{"text": existing, "created_at": ""}] if existing else []
        now = datetime.now(timezone.utc).isoformat()
        entries.append({"text": text, "created_at": now})
        supabase.table("candidates").update({"candidate_notes": _json.dumps(entries)}).eq("id", candidate_id).execute()
        return jsonify({"ok": True, "entries": entries})
    except ValueError:
        raise
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/candidates/<candidate_id>/name", methods=["PATCH"])
def update_candidate_name(candidate_id):
    user_id = get_user(request)
    name = ((request.json or {}).get("name") or "").strip()
    if not name:
        return jsonify({"error": "Name required"}), 400
    supabase.table("candidates").update({"name": name})\
        .eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/candidates/<candidate_id>/contact-info", methods=["PATCH"])
def update_candidate_contact_info(candidate_id):
    user_id = get_user(request)
    data = request.json or {}
    from datetime import datetime, timezone
    update = {"last_activity_at": datetime.now(timezone.utc).isoformat()}
    if "email" in data: update["email"] = data["email"] or None
    if "phone" in data: update["phone"] = data["phone"] or None
    supabase.table("candidates").update(update)\
        .eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/candidates/<candidate_id>/stage", methods=["PATCH"])
def move_candidate_stage(candidate_id):
    user_id = get_user(request)
    stage = (request.json or {}).get("stage")
    valid = ("screening", "contacted", "interview", "offer", "placed")
    if stage not in valid:
        return jsonify({"error": "Invalid stage"}), 400
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    stage_labels = {
        "screening": "Moved to Screening",
        "contacted": "Moved to Contacted",
        "interview": "Moved to Interview",
        "offer": "Moved to Offer",
        "placed": "Placed",
    }
    updates: dict = {"pipeline_stage": stage, "last_activity_at": now, "last_activity_label": stage_labels[stage]}
    if stage == "contacted":
        updates["contacted_at"] = now
        updates["contacted_type"] = "inmail"
    elif stage == "placed":
        updates["contacted_at"] = now
        updates["contacted_type"] = "placed"
    supabase.table("candidates").update(updates).eq("id", candidate_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True, "stage": stage})


@app.route("/api/projects/suggest-meta", methods=["POST"])
def suggest_project_meta():
    get_user(request)  # auth check
    jd_text = (request.json or {}).get("jd_text", "").strip()
    if len(jd_text) < 100:
        return jsonify({"role_category": None, "location": None, "industry": None})

    from screening import client as ai_client
    import json as _json

    CATEGORIES = ["Product", "Engineering", "IT", "Data & Analytics", "Design",
                  "Project Management", "Sales", "Marketing", "Finance", "Operations",
                  "HR", "Legal", "Consulting", "Healthcare", "Customer Success",
                  "Transformation", "Executive", "Other"]

    SALARY_BANDS = ["Under $40k", "$40k–$60k", "$60k–$80k", "$80k–$120k", "$120k–$160k", "$160k–$200k", "$200k+", "Executive / negotiable"]

    resp = ai_client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=150,
        messages=[{"role": "user", "content": (
            f"Extract from this job description:\n"
            f"- role_category: one of {CATEGORIES}\n"
            f"- location: city or 'Remote' or 'Hybrid' (blank if not mentioned)\n"
            f"- industry: company industry (e.g. Fintech, SaaS, Healthcare, Banking, E-commerce, Consulting, Tech, Media, Other)\n"
            f"- salary_band: one of {SALARY_BANDS} — infer from any salary/comp info in the JD; leave blank if not mentioned\n\n"
            f"Return JSON only, e.g. {{\"role_category\":\"Product\",\"location\":\"Sydney\",\"industry\":\"Fintech\",\"salary_band\":\"$120k–$160k\"}}\n\n"
            f"JD:\n{jd_text[:2000]}"
        )}]
    )
    text = resp.content[0].text.strip()
    if "```" in text:
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    result = _json.loads(text)
    return jsonify(result)


@app.route("/api/projects", methods=["POST"])
def create_project():
    user_id = get_user(request)
    data = request.json
    row = {
        "user_id": user_id,
        "title": data["title"],
        "jd_text": data.get("jd_text", ""),
        "hiring_manager_notes": data.get("hiring_manager_notes", ""),
    }
    for field in ("role_category", "location", "industry", "salary_band", "company_name"):
        if data.get(field):
            row[field] = data[field]
    if "disclose_company" in data:
        row["disclose_company"] = bool(data["disclose_company"])
    res = supabase.table("projects").insert(row).execute()
    jd_text = data.get("jd_text", "")
    if jd_text and len(jd_text) > 100:
        threading.Thread(
            target=_score_pool_for_project,
            args=(user_id, res.data[0]["id"], jd_text, data.get("hiring_manager_notes", "")),
            daemon=True,
        ).start()
    return jsonify(res.data[0]), 201


@app.route("/api/projects/<project_id>", methods=["GET"])
def get_project(project_id):
    user_id = get_user(request)
    project = supabase.table("projects").select("*").eq("id", project_id).eq("user_id", user_id).single().execute()
    candidates = supabase.table("candidates").select("*").eq("project_id", project_id).order("score", desc=True).execute()
    # Deduplicate by person_id — keep highest-scored entry per person
    seen_persons = set()
    deduped = []
    for c in (candidates.data or []):
        pid = c.get("person_id")
        if pid:
            if pid in seen_persons:
                continue
            seen_persons.add(pid)
        deduped.append(c)
    return jsonify({"project": project.data, "candidates": deduped})


@app.route("/api/projects/<project_id>/similar-candidates", methods=["GET"])
def similar_candidates(project_id):
    user_id = get_user(request)
    proj = supabase.table("projects").select("role_category").eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"candidates": [], "count": 0})
    role_category = proj.data.get("role_category")
    if not role_category:
        return jsonify({"candidates": [], "count": 0})
    # Find other projects with same category
    other_projects = supabase.table("projects").select("id").eq("user_id", user_id).eq("role_category", role_category).neq("id", project_id).execute()
    if not other_projects.data:
        return jsonify({"candidates": [], "count": 0})
    other_ids = [p["id"] for p in other_projects.data]
    # Get A/B grade candidates from those projects
    cands = supabase.table("candidates").select("id, name, score, grade, assessment, project_id").in_("project_id", other_ids).in_("grade", ["A", "B"]).order("score", desc=True).limit(10).execute()
    return jsonify({"candidates": cands.data or [], "count": len(cands.data or [])})


@app.route("/api/projects/<project_id>/preview-similar", methods=["POST"])
def preview_similar_candidates(project_id):
    user_id = get_user(request)
    proj = supabase.table("projects").select("jd_text, role_category, title")\
        .eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"candidates": []})
    jd_text = proj.data.get("jd_text", "")
    role_category = proj.data.get("role_category")
    if not jd_text or not role_category:
        return jsonify({"candidates": []})

    other_projects = supabase.table("projects").select("id, title")\
        .eq("user_id", user_id).eq("role_category", role_category)\
        .neq("id", project_id).execute()
    if not other_projects.data:
        return jsonify({"candidates": []})

    other_ids = [p["id"] for p in other_projects.data]
    proj_titles = {p["id"]: p["title"] for p in other_projects.data}

    cands = supabase.table("candidates")\
        .select("id, name, grade, assessment, skills, gap_note, project_id")\
        .in_("project_id", other_ids)\
        .in_("grade", ["A", "B"])\
        .eq("user_id", user_id)\
        .order("score", desc=True)\
        .limit(10).execute()
    if not cands.data:
        return jsonify({"candidates": []})

    existing = supabase.table("candidates").select("name")\
        .eq("project_id", project_id).execute()
    existing_names = {c["name"].lower() for c in (existing.data or [])}
    pool = [c for c in cands.data if c["name"].lower() not in existing_names][:10]
    if not pool:
        return jsonify({"candidates": []})

    from screening import client as ai_client, MODEL
    import json as _json

    items = "\n---\n".join([
        f"CANDIDATE {i+1}: {c['name']}\n"
        f"Profile: {(c.get('assessment') or '')[:300]}\n"
        f"Skills: {', '.join((c.get('skills') or [])[:8])}\n"
        f"Gap: {c.get('gap_note') or ''}"
        for i, c in enumerate(pool)
    ])

    try:
        resp = ai_client.messages.create(
            model=MODEL, max_tokens=600,
            system='Score each candidate against the job. Return ONLY a JSON array: [{"index": 1, "fit": "Strong match", "score": 0-100, "reason": "one short line"}]. fit must be "Strong match", "Good match", or "Partial match".',
            messages=[{"role": "user", "content": f"JOB:\n{jd_text[:800]}\n\nCANDIDATES:\n{items}"}]
        )
        text = resp.content[0].text
        assessments = _json.loads(text[text.find("["):text.rfind("]") + 1])
    except Exception:
        return jsonify({"candidates": []})

    result = []
    for a in assessments:
        idx = a.get("index", 0) - 1
        if 0 <= idx < len(pool) and a.get("score", 0) >= 72:
            c = pool[idx]
            result.append({
                "id": c["id"], "name": c["name"],
                "fit": a.get("fit", "Good match"), "score": a["score"],
                "reason": a.get("reason", ""),
                "from_project": proj_titles.get(c["project_id"], "previous role"),
                "source": "screened",
            })

    # Also check talent pool
    tp_res = supabase.table("talent_pool").select("id, name, cv_text, extracted_role")\
        .eq("user_id", user_id).execute()
    tp_pool = [t for t in (tp_res.data or []) if t["name"].lower() not in existing_names][:5]

    if tp_pool:
        tp_items = "\n---\n".join([
            f"CANDIDATE {i+1}: {t['name']}\nRole: {t.get('extracted_role','')}\n{(t.get('cv_text') or '')[:400]}"
            for i, t in enumerate(tp_pool)
        ])
        try:
            tp_resp = ai_client.messages.create(
                model=MODEL, max_tokens=400,
                system='Score each candidate against the job. Return ONLY a JSON array: [{"index": 1, "fit": "Strong match", "score": 0-100, "reason": "one short line"}]. fit must be "Strong match", "Good match", or "Partial match".',
                messages=[{"role": "user", "content": f"JOB:\n{jd_text[:800]}\n\nCANDIDATES:\n{tp_items}"}]
            )
            tp_text = tp_resp.content[0].text
            tp_assessments = _json.loads(tp_text[tp_text.find("["):tp_text.rfind("]") + 1])
            for a in tp_assessments:
                idx = a.get("index", 0) - 1
                if 0 <= idx < len(tp_pool) and a.get("score", 0) >= 72:
                    t = tp_pool[idx]
                    result.append({
                        "id": t["id"], "name": t["name"],
                        "fit": a.get("fit", "Good match"), "score": a["score"],
                        "reason": a.get("reason", ""),
                        "from_project": "Talent Pool",
                        "source": "talent_pool",
                    })
        except Exception:
            pass

    result.sort(key=lambda x: x["score"], reverse=True)
    return jsonify({"candidates": result})


# --- Talent Pool ---

@app.route("/api/talent-pool", methods=["GET"])
def get_talent_pool():
    user_id = get_user(request)
    res = supabase.table("talent_pool").select("id, name, extracted_role, extracted_skills, created_at")\
        .eq("user_id", user_id).order("created_at", desc=True).execute()
    return jsonify(res.data or [])


@app.route("/api/talent-pool", methods=["POST"])
def add_talent_pool():
    user_id = get_user(request)
    data = request.json or {}
    row = {
        "user_id": user_id,
        "name": data.get("name", "Unknown"),
        "cv_text": data.get("cv_text", ""),
        "extracted_role": data.get("extracted_role", ""),
        "extracted_skills": data.get("extracted_skills", []),
    }
    res = supabase.table("talent_pool").insert(row).execute()
    return jsonify(res.data[0]), 201


@app.route("/api/talent-pool/<entry_id>", methods=["DELETE"])
def delete_talent_pool_entry(entry_id):
    user_id = get_user(request)
    supabase.table("talent_pool").delete().eq("id", entry_id).eq("user_id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/talent-pool/<entry_id>/screen/<project_id>", methods=["POST"])
def screen_talent_pool_entry(entry_id, project_id):
    user_id = get_user(request)
    entry = supabase.table("talent_pool").select("*")\
        .eq("id", entry_id).eq("user_id", user_id).single().execute()
    if not entry.data:
        return jsonify({"error": "Not found"}), 404
    if not deduct_credit(user_id, "screen"):
        return jsonify({"error": "Insufficient credits"}), 402
    proj = supabase.table("projects").select("jd_text, hiring_manager_notes")\
        .eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"error": "Project not found"}), 404
    cv_text = entry.data["cv_text"]
    from screening import screen_cv as _screen_cv
    result = _screen_cv(proj.data["jd_text"], cv_text, hiring_manager_notes=proj.data.get("hiring_manager_notes") or "")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "project_id": project_id, "user_id": user_id,
        "name": result.get("name", entry.data["name"]),
        "source": "talent_pool", "cv_text": cv_text,
        "score": result.get("score"), "grade": result.get("grade"),
        "assessment": result.get("assessment"), "gap_note": result.get("gap_note"),
        "skills": result.get("skills", []),
        "last_activity_at": now, "last_activity_label": "Screened from Talent Pool",
    }
    candidate = supabase.table("candidates").insert(row).execute()
    proj_count = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
    supabase.table("projects").update({"candidate_count": (proj_count.data.get("candidate_count") or 0) + 1}).eq("id", project_id).execute()
    return jsonify(candidate.data[0]), 201


# --- CV Inbox ---

@app.route("/api/cv-inbox/route", methods=["POST"])
def cv_inbox_route():
    user_id = get_user(request)
    projects_res = supabase.table("projects").select("id, title, jd_text")\
        .eq("user_id", user_id).execute()
    projects = [p for p in (projects_res.data or []) if p.get("jd_text")]
    if not projects:
        return jsonify({"results": [], "error": "No jobs found"}), 200
    files = request.files.getlist("cv_files")
    if not files:
        return jsonify({"results": []}), 200
    cv_entries = []
    for f in files[:10]:
        try:
            raw = extract_text_from_file(f.read(), f.filename)
            if raw and raw.strip():
                cv_entries.append({"filename": f.filename, "text": raw.strip()})
        except Exception:
            pass
    if not cv_entries:
        return jsonify({"results": []}), 200
    from screening import client as ai_client, MODEL
    import json as _json
    jobs_block = "\n".join([f'{i+1}. [{p["id"]}] {p["title"]}: {(p.get("jd_text") or "")[:200]}' for i, p in enumerate(projects)])
    cvs_block = "\n---\n".join([f'CV {i+1}:\n{e["text"][:1500]}' for i, e in enumerate(cv_entries)])
    try:
        resp = ai_client.messages.create(
            model=MODEL, max_tokens=1000,
            system='For each CV, extract name and match to best job. Return ONLY JSON array: [{"cv_index":1,"name":"Full Name","extracted_role":"their current role","extracted_skills":["skill1","skill2"],"best_project_id":"uuid or null","confidence":0-100,"reason":"one line why this job fits"}]. Set best_project_id to null if confidence < 50.',
            messages=[{"role": "user", "content": f"JOBS:\n{jobs_block}\n\nCVs:\n{cvs_block}"}]
        )
        text = resp.content[0].text
        matches = _json.loads(text[text.find("["):text.rfind("]") + 1])
    except Exception:
        return jsonify({"results": []}), 200
    proj_map = {p["id"]: p["title"] for p in projects}
    all_projects = [{"id": p["id"], "title": p["title"]} for p in projects]
    results = []
    for m in matches:
        idx = m.get("cv_index", 0) - 1
        if 0 <= idx < len(cv_entries):
            pid = m.get("best_project_id")
            results.append({
                "filename": cv_entries[idx]["filename"],
                "cv_text": cv_entries[idx]["text"],
                "name": m.get("name", "Unknown"),
                "extracted_role": m.get("extracted_role", ""),
                "extracted_skills": m.get("extracted_skills", []),
                "best_project_id": pid,
                "best_project_title": proj_map.get(pid, "") if pid else "",
                "confidence": m.get("confidence", 0),
                "reason": m.get("reason", ""),
                "all_projects": all_projects,
            })
    return jsonify({"results": results})


@app.route("/api/cv-inbox/screen", methods=["POST"])
def cv_inbox_screen():
    user_id = get_user(request)
    data = request.json or {}
    project_id = data.get("project_id")
    cv_text = data.get("cv_text", "")
    if not project_id or not cv_text:
        return jsonify({"error": "Missing project_id or cv_text"}), 400
    if not deduct_credit(user_id, "screen"):
        return jsonify({"error": "Insufficient credits"}), 402
    proj = supabase.table("projects").select("jd_text, hiring_manager_notes")\
        .eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"error": "Project not found"}), 404
    from screening import screen_cv as _screen_cv, extract_contacts_and_strip_pii as _strip
    pii = _strip(cv_text)
    result = _screen_cv(proj.data["jd_text"], pii["cv_text"], hiring_manager_notes=proj.data.get("hiring_manager_notes") or "")
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "project_id": project_id, "user_id": user_id,
        "name": result.get("name", "Unknown"), "source": "cv_inbox",
        "cv_text": pii["cv_text"], "email": pii.get("email"), "phone": pii.get("phone"),
        "score": result.get("score"), "grade": result.get("grade"),
        "assessment": result.get("assessment"), "gap_note": result.get("gap_note"),
        "skills": result.get("skills", []),
        "last_activity_at": now, "last_activity_label": "Screened via CV Inbox",
    }
    candidate = supabase.table("candidates").insert(row).execute()
    proj_count = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
    supabase.table("projects").update({"candidate_count": (proj_count.data.get("candidate_count") or 0) + 1}).eq("id", project_id).execute()
    return jsonify(candidate.data[0]), 201


@app.route("/api/projects/<project_id>", methods=["PATCH"])
def update_project(project_id):
    user_id = get_user(request)
    data = request.json
    allowed = {k: data[k] for k in ("title", "jd_text", "hiring_manager_notes", "role_category", "location", "industry", "salary_band", "company_name", "disclose_company") if k in data}
    res = supabase.table("projects").update(allowed).eq("id", project_id).eq("user_id", user_id).execute()
    return jsonify(res.data[0])


# --- Screening ---

@app.route("/api/screen", methods=["POST"])
def screen_candidate():
    user_id = get_user(request)
    project_id = request.form.get("project_id")
    linkedin_url = request.form.get("linkedin_url", "").strip() or None

    # Dedup by LinkedIn URL before charging a credit
    if linkedin_url:
        existing = supabase.table("candidates").select("*").eq("project_id", project_id).eq("user_id", user_id).eq("linkedin_url", linkedin_url).execute()
        if existing.data:
            return jsonify(existing.data[0]), 200

    if not deduct_credit(user_id, "screen"):
        return jsonify({"error": "Insufficient credits"}), 402

    project = supabase.table("projects").select("jd_text, hiring_manager_notes").eq("id", project_id).eq("user_id", user_id).single().execute()
    jd_text = project.data["jd_text"]
    hiring_manager_notes = project.data.get("hiring_manager_notes") or ""

    file = request.files.get("cv_file")
    if file:
        raw_text = extract_text_from_file(file.read(), file.filename)
        source = file.filename
    else:
        raw_text = request.form.get("cv_text", "")
        source = "paste"

    # Strip PII and extract contacts before screening or storing
    pii_result = extract_contacts_and_strip_pii(raw_text)
    cv_text = pii_result["cv_text"]

    result = screen_cv(jd_text, cv_text, hiring_manager_notes=hiring_manager_notes)

    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat()
    row = {
        "project_id": project_id,
        "user_id": user_id,
        "name": result.get("name", "Unknown"),
        "source": source,
        "score": result.get("score"),
        "grade": result.get("grade"),
        "assessment": result.get("assessment"),
        "gap_note": result.get("gap_note"),
        "skills": result.get("skills", []),
        "cv_text": cv_text,
        "email": pii_result.get("email"),
        "phone": pii_result.get("phone"),
        "last_activity_at": now,
        "last_activity_label": "Screened",
    }
    if linkedin_url:
        row["linkedin_url"] = linkedin_url

    # Dedup by name — update existing record if same person already screened for this project
    norm_name = result.get("name", "").strip().lower()
    existing_by_name = None
    if norm_name:
        name_check = supabase.table("candidates").select("id").eq("project_id", project_id)\
            .ilike("name", norm_name).limit(1).execute()
        if name_check.data:
            existing_by_name = name_check.data[0]["id"]

    if existing_by_name:
        candidate = supabase.table("candidates").update(row).eq("id", existing_by_name).execute()
        is_new = False
    else:
        candidate = supabase.table("candidates").insert(row).execute()
        is_new = True

    if is_new:
        proj = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
        supabase.table("projects").update({"candidate_count": (proj.data.get("candidate_count") or 0) + 1}).eq("id", project_id).execute()

    # Background: extract profile, upsert talent_pool, link person_id, log event
    threading.Thread(
        target=_upsert_talent_pool,
        args=(user_id, result.get("name", "Unknown"), cv_text, result.get("skills", []),
              pii_result, linkedin_url, candidate.data[0]["id"], project_id),
        daemon=True,
    ).start()

    return jsonify(candidate.data[0]), 201


@app.route("/api/screen-page", methods=["POST"])
def screen_page():
    try:
        user_id = get_user(request)
    except Exception as e:
        app.logger.error(f"screen-page auth error: {e}")
        return jsonify({"error": "Unauthorized"}), 401

    try:
        data = request.json or {}
        project_id = data.get("project_id")
        candidates = data.get("candidates", [])
        app.logger.info(f"screen-page: project={project_id} candidates={len(candidates)}")

        if not candidates:
            return jsonify({"error": "No candidates provided"}), 400

        if not deduct_credit(user_id, "screen_page"):
            return jsonify({"error": "Insufficient credits"}), 402

        project = supabase.table("projects").select("jd_text").eq("id", project_id).eq("user_id", user_id).single().execute()
        if not project.data:
            return jsonify({"error": "Project not found"}), 404
        jd_text = project.data.get("jd_text", "")

        # Screen all candidates in parallel (I/O-bound Claude API calls)
        screened = []
        def _screen_one(cand):
            return cand, screen_cv(jd_text, cand.get("text", ""))

        with ThreadPoolExecutor(max_workers=min(len(candidates), 8)) as pool:
            futures = {pool.submit(_screen_one, c): c for c in candidates}
            for future in as_completed(futures):
                try:
                    screened.append(future.result())
                except Exception as e:
                    app.logger.error(f"screen-page screening error ({futures[future].get('name')}): {e}")

        # Insert results serially to avoid concurrent Supabase connection issues
        results = []
        new_count = 0
        for cand, result in screened:
            try:
                cand_url = (cand.get("url") or "").strip() or None
                # Dedup by LinkedIn URL — return existing record without re-inserting
                if cand_url:
                    existing = supabase.table("candidates").select("*").eq("project_id", project_id).eq("user_id", user_id).eq("linkedin_url", cand_url).execute()
                    if existing.data:
                        results.append(existing.data[0])
                        continue
                row = {
                    "project_id": project_id,
                    "user_id": user_id,
                    "name": result.get("name", cand.get("name", "Unknown")),
                    "source": "linkedin_search",
                    "score": result.get("score"),
                    "grade": result.get("grade"),
                    "assessment": result.get("assessment"),
                    "gap_note": result.get("gap_note"),
                    "skills": result.get("skills", []),
                }
                if cand_url:
                    row["linkedin_url"] = cand_url
                saved = supabase.table("candidates").insert(row).execute()
                results.append(saved.data[0])
                new_count += 1
            except Exception as e:
                app.logger.error(f"screen-page insert error ({cand.get('name')}): {e}")

        if new_count:
            proj = supabase.table("projects").select("candidate_count").eq("id", project_id).single().execute()
            supabase.table("projects").update({"candidate_count": (proj.data.get("candidate_count") or 0) + new_count}).eq("id", project_id).execute()

        return jsonify({"results": results})
    except Exception as e:
        app.logger.error(f"screen-page unhandled error: {e}", exc_info=True)
        return jsonify({"error": str(e)}), 500


FORMAT_CV_SCHEMA = """{
  "name": "Full name (or 'Candidate A' for sell-in)",
  "position": "Current or most recent job title",
  "location": "City only",
  "availability": "Notice period or availability; empty string if not stated",
  "pitch_bullets": [
    "Bullet 1 — most impressive credential/achievement specific to the role",
    "Bullet 2 — key achievement with numbers or scope",
    "Bullet 3 — direct role-fit or domain expertise"
  ],
  "experience": [
    {
      "company": "Employer name (or generic descriptor for sell-in)",
      "dates": "Overall span e.g. Jan 2019 - Present",
      "roles": [
        {"title": "Job title", "dates": "Mon YYYY - Mon YYYY", "bullets": ["Achievement..."]}
      ]
    }
  ],
  "education": [
    {"qualification": "Degree name", "institution": "University (empty string for sell-in)", "dates": "YYYY - YYYY"}
  ],
  "languages": ["Language (Level)"],
  "certifications": ["Certification name"],
  "competencies": ["skill area"]
}"""


@app.route("/api/candidates/<candidate_id>/format-cv", methods=["POST"])
def format_cv(candidate_id):
    user_id = get_user(request)
    data = request.json or {}
    mode = data.get("mode", "sellin")  # sellin = anonymised sell-in; full = named

    try:
        candidate = supabase.table("candidates")\
            .select("cv_text, name, assessment, gap_note, skills, projects(jd_text)")\
            .eq("id", candidate_id).eq("user_id", user_id)\
            .single().execute()
    except Exception:
        return jsonify({"error": "Candidate not found."}), 404
    c = candidate.data
    cv_text = (c.get("cv_text") or "").strip()
    jd_text = ((c.get("projects") or {}).get("jd_text") or "").strip()

    # Fall back to synthesising from stored fields if no raw CV text
    if len(cv_text) < 50:
        parts = [f"Name: {c.get('name', 'Unknown')}"]
        if c.get("assessment"): parts.append(f"Profile summary: {c['assessment']}")
        if c.get("skills"):     parts.append(f"Skills: {', '.join(c['skills'])}")
        if c.get("gap_note"):   parts.append(f"Notes: {c['gap_note']}")
        cv_text = "\n".join(parts)
        if len(cv_text) < 50:
            return jsonify({"error": "Not enough candidate data to generate a CV. Please upload their CV file first."}), 404

    # Fetch user's template (prefer mode-matched, fall back to either)
    template_text = None
    for t_type in (("sellin_cv", "formatted_cv") if mode == "sellin" else ("formatted_cv", "sellin_cv")):
        tmpl = supabase.table("user_templates")\
            .select("content")\
            .eq("user_id", user_id)\
            .eq("template_type", t_type)\
            .limit(1).execute()
        if tmpl.data and len(tmpl.data) > 0 and tmpl.data[0].get("content"):
            template_text = tmpl.data[0]["content"]
            break

    # Fetch branding images
    header_image = None
    footer_image = None
    for img_type in ("cv_header_image", "cv_footer_image"):
        img_row = supabase.table("user_templates")\
            .select("content")\
            .eq("user_id", user_id)\
            .eq("template_type", img_type)\
            .limit(1).execute()
        if img_row.data and img_row.data[0].get("content"):
            if img_type == "cv_header_image":
                header_image = img_row.data[0]["content"]
            else:
                footer_image = img_row.data[0]["content"]

    anonymise = (mode == "sellin")

    system = (
        "You are an expert recruiter reformatting a candidate CV into a structured JSON for client presentation.\n\n"
        "RULES:\n"
        "• Use ONLY information in the CV. Never invent employers, dates, numbers or skills.\n"
        "• Remove ALL contact details: no email, phone, address, LinkedIn/GitHub URLs, photo, DOB, nationality, ID numbers.\n"
        "• Experience in reverse-chronological order. Use 'Present' for current roles.\n"
        "• Group all roles at the same employer into ONE experience entry, roles newest-first.\n"
        "• Tighten bullets: strong action verbs, past tense for past roles, present tense for current role.\n"
        "• Do NOT add any fact, number, tool or achievement not stated in the CV.\n"
        "• NEVER claim language fluency beyond what the CV states (fluent ≠ native).\n"
        "• competencies: 5–10 short skill areas, most relevant first; deduplicate.\n"
        "• Omit sections with no content (empty list).\n"
        "• availability: set ONLY if the CV explicitly states a notice period or start date (e.g. '1 month notice', 'immediately available'). Otherwise MUST be empty string \"\". Never copy location into this field.\n"
    )

    if anonymise:
        system += (
            "\nANONYMISATION (sell-in mode):\n"
            "• Set name to 'Candidate A'.\n"
            "• In experience entries, replace company names with generic descriptors "
            "(e.g. 'Global Investment Bank', 'Big 4 Consulting Firm', 'Leading Technology Company', "
            "'International Professional Services Firm', 'ASX-Listed Financial Services Group').\n"
            "• Set all education institution fields to empty string.\n"
            "• EXCEPTION: In pitch_bullets you MAY name specific employers where it strongly sells "
            "the candidate (e.g. 'P&L ownership at Goldman Sachs').\n"
        )

    if jd_text:
        system += (
            "\nPITCH BULLETS — 3 bullets tailored to the job description:\n"
            "• Reference concrete, specific achievements or credentials from the CV.\n"
            "• Tailor every bullet explicitly to the JD requirements.\n"
            "• Lead with the most impressive fact (years, scope, numbers, outcomes).\n"
            "• 1–2 sentences each. Cover: domain expertise, a key achievement, direct role-fit.\n"
            "• NEVER claim a JD requirement the CV doesn't evidence.\n"
            f"\nJOB DESCRIPTION:\n{jd_text[:2000]}\n"
        )
    else:
        system += (
            "\nPITCH BULLETS: No JD supplied — write 3 bullets selling the candidate's strongest "
            "credentials in general (domain expertise, key achievement, certifications/languages).\n"
        )

    if template_text:
        system += (
            "\nAGENCY TEMPLATE (for reference on section structure/wording style — "
            "follow the spirit of this template in how you write the experience bullets and section content):\n"
            + template_text[:2000] + "\n"
        )

    try:
        import anthropic as _anthropic, json as _json, re as _re
        _client = _anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
        response = _client.messages.create(
            model="claude-opus-4-7",
            max_tokens=6000,
            system=system,
            messages=[{"role": "user", "content": (
                f"Format this CV and return ONLY valid JSON matching this exact schema:\n{FORMAT_CV_SCHEMA}\n\nCV:\n{cv_text}"
            )}],
        )
        text = response.content[0].text.strip()
        match = _re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
        if match:
            text = match.group(1).strip()
        cv_data = _json.loads(text)
        return jsonify({
            "cv_data": cv_data,
            "pitch_bullets": cv_data.get("pitch_bullets") or [],
            "used_template": bool(template_text),
            "header_image": header_image,
            "footer_image": footer_image,
        })
    except Exception as exc:
        app.logger.error(f"format-cv error: {exc}", exc_info=True)
        return jsonify({"error": str(exc)}), 500


@app.route("/api/candidates/<candidate_id>/pitch", methods=["POST"])
def pitch_candidate(candidate_id):
    user_id = get_user(request)
    rows = supabase.table("candidates").select("*, projects(jd_text)").eq("id", candidate_id).execute()
    c = rows.data[0] if rows.data else None
    if not c:
        return jsonify({"error": "Not found"}), 404
    # ownership: direct or via project
    if c.get("user_id") != user_id:
        if c.get("project_id"):
            proj = supabase.table("projects").select("id").eq("id", c["project_id"]).eq("user_id", user_id).execute()
            if not proj.data:
                return jsonify({"error": "Not found"}), 404
        else:
            return jsonify({"error": "Not found"}), 404
    cv_text = (request.json or {}).get("cv_text") or c.get("cv_text") or ""
    jd_text = (c.get("projects") or {}).get("jd_text") or ""
    result = generate_pitch(jd_text, cv_text, c["name"])
    supabase.table("candidates").update({"pitch_bullets": result["bullets"]}).eq("id", candidate_id).execute()
    return jsonify(result)


# --- Credits & Subscriptions ---

@app.route("/api/credits", methods=["GET"])
def get_credits():
    user_id = get_user(request)
    profile = supabase.table("profiles").select(
        "credits, referral_code, subscription_plan, subscription_status"
    ).eq("id", user_id).single().execute()
    return jsonify(profile.data)


@app.route("/api/subscription", methods=["GET"])
def get_subscription():
    user_id = get_user(request)
    profile = supabase.table("profiles").select(
        "subscription_plan, subscription_status, subscription_id"
    ).eq("id", user_id).single().execute()
    return jsonify(profile.data)


@app.route("/api/subscriptions/checkout", methods=["POST"])
def create_subscription_checkout():
    user_id = get_user(request)
    plan_id = request.json.get("plan")
    plan = SUBSCRIPTION_PLANS.get(plan_id)
    if not plan:
        return jsonify({"error": "Invalid plan"}), 400

    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        line_items=[{"price": plan["price_id"], "quantity": 1}],
        mode="subscription",
        client_reference_id=user_id,
        success_url=f"{os.getenv('FRONTEND_URL')}/dashboard?subscribed=true",
        cancel_url=f"{os.getenv('FRONTEND_URL')}/dashboard",
        metadata={"user_id": user_id, "plan": plan_id},
        subscription_data={
            "metadata": {"user_id": user_id, "plan": plan_id, "credits": str(plan["credits"])}
        },
    )
    return jsonify({"url": session.url})


@app.route("/api/credits/checkout", methods=["POST"])
def create_checkout():
    user_id = get_user(request)
    pack_id = request.json.get("pack")
    custom_credits = request.json.get("custom_credits")

    if custom_credits is not None:
        try:
            custom_credits = int(custom_credits)
        except (ValueError, TypeError):
            return jsonify({"error": "Invalid custom amount"}), 400
        if custom_credits < 30:
            return jsonify({"error": "Minimum 30 credits"}), 400
        price_cents = custom_credits * 30  # 30¢ per credit
        name = f"El Jefe AI — {custom_credits} Credits"
        meta_pack = "custom"
        credits_to_grant = custom_credits
    else:
        pack = CREDIT_PACKS.get(pack_id)
        if not pack:
            return jsonify({"error": "Invalid pack"}), 400
        price_cents = pack["price_cents"]
        name = f"El Jefe AI — {pack_id.title()} Pack ({pack['credits']} credits)"
        meta_pack = pack_id
        credits_to_grant = pack["credits"]

    session = stripe.checkout.Session.create(
        payment_method_types=["card"],
        line_items=[{
            "price_data": {
                "currency": "usd",
                "product_data": {"name": name},
                "unit_amount": price_cents,
            },
            "quantity": 1,
        }],
        mode="payment",
        success_url=f"{os.getenv('FRONTEND_URL')}/dashboard?credits=added",
        cancel_url=f"{os.getenv('FRONTEND_URL')}/dashboard",
        metadata={"user_id": user_id, "pack": meta_pack, "credits": credits_to_grant},
    )
    return jsonify({"url": session.url})


@app.route("/api/webhooks/stripe", methods=["POST"])
def stripe_webhook():
    payload = request.data
    sig = request.headers.get("Stripe-Signature")
    try:
        event = stripe.Webhook.construct_event(payload, sig, os.getenv("STRIPE_WEBHOOK_SECRET"))
    except Exception:
        return jsonify({"error": "Invalid signature"}), 400

    obj = event["data"]["object"]

    if event["type"] == "checkout.session.completed":
        mode = obj.get("mode")
        meta = obj.get("metadata", {})
        user_id = meta.get("user_id") or obj.get("client_reference_id")
        if not user_id:
            return jsonify({"ok": True})

        if mode == "payment":
            # One-time credit pack purchase
            credits = int(meta.get("credits", 0))
            profile = supabase.table("profiles").select("credits").eq("id", user_id).single().execute()
            new_total = profile.data["credits"] + credits
            supabase.table("profiles").update({"credits": new_total}).eq("id", user_id).execute()
            supabase.table("credit_transactions").insert({
                "user_id": user_id, "amount": credits,
                "type": "purchase", "description": f"{meta.get('pack')} pack — {credits} credits",
                "stripe_payment_intent": obj.get("payment_intent"),
            }).execute()

        elif mode == "subscription":
            # Store customer + subscription IDs; credits granted on invoice.paid
            customer_id = obj.get("customer")
            subscription_id = obj.get("subscription")
            plan_id = meta.get("plan")
            supabase.table("profiles").update({
                "stripe_customer_id": customer_id,
                "subscription_id": subscription_id,
                "subscription_plan": plan_id,
                "subscription_status": "active",
            }).eq("id", user_id).execute()

    elif event["type"] == "invoice.paid":
        # Grant monthly credits on every billing cycle
        sub_id = obj.get("subscription")
        if not sub_id:
            return jsonify({"ok": True})
        profile = supabase.table("profiles").select(
            "id, credits, subscription_plan"
        ).eq("subscription_id", sub_id).maybe_single().execute()
        if not profile.data:
            return jsonify({"ok": True})
        user_id = profile.data["id"]
        plan_id = profile.data.get("subscription_plan")
        plan = SUBSCRIPTION_PLANS.get(plan_id)
        if plan:
            monthly_credits = plan["credits"]
            new_total = profile.data["credits"] + monthly_credits
            supabase.table("profiles").update({"credits": new_total}).eq("id", user_id).execute()
            supabase.table("credit_transactions").insert({
                "user_id": user_id, "amount": monthly_credits,
                "type": "subscription", "description": f"{plan_id} plan — monthly {monthly_credits} credits",
            }).execute()

    elif event["type"] == "customer.subscription.updated":
        sub_id = obj.get("id")
        status = obj.get("status")
        supabase.table("profiles").update({"subscription_status": status}).eq("subscription_id", sub_id).execute()

    elif event["type"] == "customer.subscription.deleted":
        sub_id = obj.get("id")
        supabase.table("profiles").update({
            "subscription_status": "canceled",
            "subscription_plan": None,
            "subscription_id": None,
        }).eq("subscription_id", sub_id).execute()

    return jsonify({"ok": True})


@app.route("/api/preferences", methods=["GET"])
def get_preferences():
    user_id = get_user(request)
    res = supabase.table("profiles").select("language, currency").eq("id", user_id).single().execute()
    return jsonify(res.data or {})


@app.route("/api/preferences", methods=["PATCH"])
def save_preferences():
    user_id = get_user(request)
    data = request.json or {}
    allowed = {k: data[k] for k in ("language", "currency") if k in data}
    supabase.table("profiles").update(allowed).eq("id", user_id).execute()
    return jsonify({"ok": True})


@app.route("/api/templates", methods=["GET"])
def get_templates():
    user_id = get_user(request)
    res = supabase.table("user_templates").select("template_type, content").eq("user_id", user_id).execute()
    return jsonify({row["template_type"]: row["content"] for row in (res.data or [])})


@app.route("/api/templates", methods=["POST"])
def save_template():
    user_id = get_user(request)
    body = request.json or {}
    template_type = body.get("template_type", "").strip()
    content = body.get("content", "")
    if not template_type:
        return jsonify({"error": "template_type required"}), 400
    supabase.table("user_templates").upsert({
        "user_id": user_id,
        "template_type": template_type,
        "content": content,
        "updated_at": "now()",
    }, on_conflict="user_id,template_type").execute()
    return jsonify({"ok": True})


def _extract_docx_branding(raw: bytes):
    """Return (header_data_url, footer_data_url) extracted from a .docx, or (None, None)."""
    try:
        import io as _io, base64 as _b64
        from docx import Document as _Document
        doc = _Document(_io.BytesIO(raw))
        results = {}
        for key, getter in [("header", lambda s: s.header.part), ("footer", lambda s: s.footer.part)]:
            for section in doc.sections:
                try:
                    part = getter(section)
                    for rel in part.rels.values():
                        if "image" in rel.reltype.lower():
                            blob = rel.target_part.blob
                            mime = rel.target_part.content_type or "image/png"
                            results[key] = f"data:{mime};base64,{_b64.b64encode(blob).decode()}"
                            break
                    if key in results:
                        break
                except Exception:
                    continue
        return results.get("header"), results.get("footer")
    except Exception:
        return None, None


@app.route("/api/templates/upload", methods=["POST"])
def upload_cv_template():
    import io
    user_id = get_user(request)
    template_type = request.form.get("template_type", "").strip()
    if template_type not in ("formatted_cv", "sellin_cv"):
        return jsonify({"error": "Invalid template type"}), 400
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file provided"}), 400

    filename = (file.filename or "").lower()
    raw = file.read()

    if filename.endswith(".pdf"):
        import pdfplumber
        with pdfplumber.open(io.BytesIO(raw)) as pdf:
            content = "\n".join(page.extract_text() or "" for page in pdf.pages)
        header_image, footer_image = None, None
    elif filename.endswith(".docx"):
        from docx import Document
        doc = Document(io.BytesIO(raw))
        content = "\n".join(para.text for para in doc.paragraphs)
        header_image, footer_image = _extract_docx_branding(raw)
    else:
        return jsonify({"error": "Only .docx and .pdf files are supported"}), 400

    content = content.strip()
    rows = [
        (template_type, content),
        (f"{template_type}_filename", file.filename or ""),
        (f"{template_type}_chars", str(len(content))),
    ]
    if header_image:
        rows.append(("cv_header_image", header_image))
    if footer_image:
        rows.append(("cv_footer_image", footer_image))

    for t_type, t_content in rows:
        supabase.table("user_templates").upsert({
            "user_id": user_id,
            "template_type": t_type,
            "content": t_content,
            "updated_at": "now()",
        }, on_conflict="user_id,template_type").execute()

    return jsonify({"ok": True, "chars": len(content), "branding_extracted": bool(header_image or footer_image)})


@app.route("/api/templates/upload-image", methods=["POST"])
def upload_branding_image():
    import base64
    user_id = get_user(request)
    template_type = request.form.get("template_type", "").strip()
    if template_type not in ("cv_header_image", "cv_footer_image"):
        return jsonify({"error": "Invalid template type"}), 400
    file = request.files.get("file")
    if not file:
        return jsonify({"error": "No file provided"}), 400
    mime = file.content_type or "image/png"
    if not mime.startswith("image/"):
        return jsonify({"error": "File must be a PNG or JPG image"}), 400
    raw = file.read()
    if len(raw) > 2_000_000:
        return jsonify({"error": "Image too large — please use an image under 2MB"}), 400
    data_url = f"data:{mime};base64,{base64.b64encode(raw).decode()}"
    supabase.table("user_templates").upsert({
        "user_id": user_id,
        "template_type": template_type,
        "content": data_url,
        "updated_at": "now()",
    }, on_conflict="user_id,template_type").execute()
    return jsonify({"ok": True, "size": len(raw)})


@app.route("/api/chat", methods=["POST"])
def chat():
    user_id = get_user(request)
    question = (request.json or {}).get("message", "").strip()
    if not question:
        return jsonify({"error": "No message"}), 400

    # Load all candidates across all projects for this user
    rows = supabase.table("candidates") \
        .select("name, score, grade, assessment, gap_note, skills, projects(title)") \
        .eq("user_id", user_id) \
        .order("score", desc=True) \
        .execute()

    if not rows.data:
        return jsonify({"answer": "You haven't screened any candidates yet. Upload CVs to a project to get started."})

    lines = []
    for c in rows.data:
        proj = (c.get("projects") or {}).get("title", "Unknown")
        skills = ", ".join(c.get("skills") or [])
        lines.append(
            f"- {c['name']} | Grade: {c.get('grade','?')} | Score: {c.get('score','?')}/100 "
            f"| Project: {proj} | {c.get('assessment','')} | Skills: {skills}"
            + (f" | Gap: {c['gap_note']}" if c.get("gap_note") else "")
        )

    from screening import client as ai_client, MODEL
    resp = ai_client.messages.create(
        model=MODEL,
        max_tokens=600,
        system=[{
            "type": "text",
            "text": (
                "You are El Jefe AI, a sharp recruiter's assistant. "
                "Answer conversationally — like a smart colleague, not a report. "
                "No markdown tables, no headers, no horizontal rules. "
                "Use plain sentences. If listing people, use a simple bullet list (- Name: reason). "
                "Be specific — name real candidates, scores, grades. Keep it tight: 2-4 sentences or a short list max.\n\n"
                f"CANDIDATE DATABASE ({len(rows.data)} candidates screened):\n" + "\n".join(lines)
            ),
            "cache_control": {"type": "ephemeral"},
        }],
        messages=[{"role": "user", "content": question}],
    )
    return jsonify({"answer": resp.content[0].text, "count": len(rows.data)})


@app.route("/api/cron/follow-up-reminders", methods=["GET", "POST"])
def cron_follow_up_reminders():
    secret = request.headers.get("X-Cron-Secret") or request.args.get("secret", "")
    expected = os.environ.get("CRON_SECRET", "")
    if not expected or secret != expected:
        return jsonify({"error": "Unauthorized"}), 401

    from datetime import datetime, timezone, timedelta
    from collections import defaultdict
    import requests as _req

    cutoff = (datetime.now(timezone.utc) - timedelta(days=7)).isoformat()
    rows = supabase.table("candidates")\
        .select("id, name, score, grade, user_id, last_activity_at")\
        .eq("pipeline_stage", "contacted")\
        .lt("last_activity_at", cutoff)\
        .execute()

    if not rows.data:
        return jsonify({"ok": True, "sent": 0, "stale": 0})

    by_user: dict = defaultdict(list)
    for c in rows.data:
        by_user[c["user_id"]].append(c)

    resend_key = os.environ.get("RESEND_API_KEY", "")
    sent = 0
    for user_id, candidates in by_user.items():
        try:
            user_resp = supabase.auth.admin.get_user_by_id(user_id)
            email = user_resp.user.email if user_resp and user_resp.user else None
            if not email or not resend_key:
                continue
            rows_html = "".join(
                f"<tr><td style='padding:6px 12px;border-bottom:1px solid #1e293b'>{c['name']}</td>"
                f"<td style='padding:6px 12px;border-bottom:1px solid #1e293b;text-align:center'>{c['score']}</td>"
                f"<td style='padding:6px 12px;border-bottom:1px solid #1e293b;color:#64748b'>"
                f"{round((datetime.now(timezone.utc) - datetime.fromisoformat(c['last_activity_at'].replace('Z','+00:00'))).days)} days ago"
                f"</td></tr>"
                for c in sorted(candidates, key=lambda x: x["score"], reverse=True)
            )
            html = f"""
<div style="font-family:-apple-system,sans-serif;background:#0d0d0d;color:#e2e8f0;padding:32px;max-width:520px;margin:0 auto;border-radius:12px">
  <img src="https://eljefe.tech/logo.png" alt="El Jefe" style="height:24px;margin-bottom:20px;display:block" />
  <h1 style="font-size:20px;font-weight:700;margin:0 0 8px">Follow-up reminder</h1>
  <p style="color:#64748b;font-size:14px;margin:0 0 24px">
    {len(candidates)} candidate{'s' if len(candidates) > 1 else ''} in <strong style="color:#38bdf8">Contacted</strong> with no activity for 7+ days.
  </p>
  <table style="width:100%;border-collapse:collapse;font-size:13px">
    <thead><tr style="color:#475569;font-size:11px;text-transform:uppercase;letter-spacing:1px">
      <th style="padding:4px 12px;text-align:left">Candidate</th>
      <th style="padding:4px 12px">Score</th>
      <th style="padding:4px 12px;text-align:left">Last activity</th>
    </tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  <a href="https://eljefe.tech" style="display:inline-block;margin-top:24px;background:#81e4c4;color:#0d0d0d;padding:10px 20px;border-radius:8px;font-weight:700;font-size:13px;text-decoration:none">Open El Jefe →</a>
</div>"""
            _req.post("https://api.resend.com/emails",
                headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                json={"from": "El Jefe AI <noreply@eljefe.ai>", "to": [email],
                      "subject": f"⏰ {len(candidates)} candidate{'s' if len(candidates) > 1 else ''} need a follow-up",
                      "html": html},
                timeout=10,
            )
            sent += 1
        except Exception:
            continue

    return jsonify({"ok": True, "sent": sent, "stale": len(rows.data)})


# ── Shareable HM links ────────────────────────────────────────────────────────

@app.route("/api/projects/<project_id>/share", methods=["POST"])
def create_share(project_id):
    try:
        user_id = get_user(request)
    except ValueError:
        return jsonify({"error": "Unauthorized"}), 401

    # Verify project belongs to user
    proj = supabase.table("projects").select("id, title").eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"error": "Project not found"}), 404

    # Check / deduct credits
    if not deduct_credit(user_id, "share"):
        return jsonify({"error": "INSUFFICIENT_CREDITS"}), 402

    import secrets as _secrets
    from datetime import datetime as _dt, timedelta as _td, timezone as _tz
    token = _secrets.token_urlsafe(24)
    expires_at = (_dt.now(_tz.utc) + _td(days=14)).isoformat()

    supabase.table("project_shares").insert({
        "token": token, "project_id": project_id,
        "user_id": user_id, "expires_at": expires_at,
    }).execute()

    frontend_url = os.environ.get("FRONTEND_URL", "https://eljefe.tech")
    return jsonify({"token": token, "url": f"{frontend_url}/share/{token}", "expires_at": expires_at})


@app.route("/api/share/<token>", methods=["GET"])
def get_share(token):
    from datetime import datetime as _dt, timezone as _tz
    try:
        share = supabase.table("project_shares").select("*").eq("token", token).single().execute()
    except Exception:
        return jsonify({"error": "Not found"}), 404
    if not share.data:
        return jsonify({"error": "Not found"}), 404

    if _dt.fromisoformat(share.data["expires_at"].replace("Z", "+00:00")) < _dt.now(_tz.utc):
        return jsonify({"error": "Link expired"}), 410

    project_id = share.data["project_id"]
    proj = supabase.table("projects").select("title, company_name, disclose_company").eq("id", project_id).single().execute()

    try:
        candidates = supabase.table("candidates")\
            .select("id, name, grade, assessment, pitch_bullets, skills, source, gap_note, cv_text, notes")\
            .eq("project_id", project_id)\
            .in_("grade", ["A", "B"])\
            .order("score", desc=True)\
            .execute()
    except Exception:
        candidates = supabase.table("candidates")\
            .select("id, name, grade, assessment, pitch_bullets, skills, source, gap_note, cv_text")\
            .eq("project_id", project_id)\
            .in_("grade", ["A", "B"])\
            .order("score", desc=True)\
            .execute()

    fit_label = {"A": "Strong fit", "B": "Good fit"}
    cands_out = []
    for c in (candidates.data or []):
        cands_out.append({
            "id": c["id"],
            "name": c["name"],
            "fit": fit_label.get(c["grade"], "Good fit"),
            "assessment": c["assessment"],
            "gap_note": c.get("gap_note") or "",
            "pitch_bullets": c.get("pitch_bullets") or [],
            "skills": (c.get("skills") or [])[:8],
            "source": c.get("source") or "",
            "cv_text": c.get("cv_text") or "",
            "notes": c.get("notes") or "",
        })

    title = proj.data.get("title", "Role") if proj.data else "Role"
    company = proj.data.get("company_name") if (proj.data and proj.data.get("disclose_company")) else None

    return jsonify({
        "title": title,
        "company": company,
        "expires_at": share.data["expires_at"],
        "candidates": cands_out,
    })


@app.route("/api/share/<token>/comment", methods=["POST"])
def post_share_comment(token):
    from datetime import datetime as _dt, timezone as _tz
    try:
        share = supabase.table("project_shares").select("expires_at, user_id, project_id").eq("token", token).single().execute()
    except Exception:
        return jsonify({"error": "Not found"}), 404
    if not share.data:
        return jsonify({"error": "Not found"}), 404
    if _dt.fromisoformat(share.data["expires_at"].replace("Z", "+00:00")) < _dt.now(_tz.utc):
        return jsonify({"error": "Link expired"}), 410

    data = request.get_json() or {}
    candidate_id = data.get("candidate_id", "").strip()
    commenter_name = (data.get("commenter_name", "") or "Hiring Manager").strip()[:80]
    body = data.get("body", "").strip()[:1000]
    decision = data.get("decision", "").strip()[:20]

    DECISION_LABELS = {
        "interested": "🟢 Interested — please arrange an interview.",
        "need_more": "💬 Need more information — please provide further details.",
        "not_suitable": "❌ Not suitable for this role at this time.",
    }
    if decision and not body:
        body = DECISION_LABELS.get(decision, f"Decision: {decision}")

    if not candidate_id or not body:
        return jsonify({"error": "Missing fields"}), 400

    row = supabase.table("share_comments").insert({
        "token": token, "candidate_id": candidate_id,
        "commenter_name": commenter_name, "body": body,
    }).execute()

    # Log HM decision as a candidate event + create notification + send email
    if decision in DECISION_LABELS:
        try:
            cand = supabase.table("candidates").select("person_id, name").eq("id", candidate_id).single().execute()
            person_id = cand.data.get("person_id") if cand.data else None
            cand_name = cand.data.get("name", "Candidate") if cand.data else "Candidate"
            event_map = {
                "interested":   ("hm_interested",  "positive"),
                "need_more":    ("hm_need_more",   "neutral"),
                "not_suitable": ("hm_rejected",    "negative"),
            }
            etype, outcome = event_map.get(decision, ("hm_decision", "neutral"))
            recruiter_id = share.data["user_id"]
            project_id   = share.data.get("project_id")
            log_event(
                recruiter_id, etype,
                person_id=person_id, candidate_id=candidate_id,
                project_id=project_id,
                outcome=outcome, metadata={"decision": decision}
            )

            # Notification titles
            notif_titles = {
                "interested":   f"✅ {cand_name} is interested",
                "need_more":    f"💬 {cand_name} needs more info",
                "not_suitable": f"❌ {cand_name} is not suitable",
            }
            notif_title = notif_titles.get(decision, f"HM decision on {cand_name}")

            # Fetch project title for context
            proj_title = ""
            try:
                pr = supabase.table("projects").select("title").eq("id", project_id).single().execute()
                proj_title = pr.data.get("title", "") if pr.data else ""
            except Exception:
                pass

            # Insert in-app notification
            supabase.table("notifications").insert({
                "user_id": recruiter_id,
                "type": etype,
                "title": notif_title,
                "body": f"{proj_title} · by {commenter_name}",
                "candidate_id": candidate_id,
                "project_id": project_id,
            }).execute()

            # Send Resend email to recruiter
            resend_key = os.environ.get("RESEND_API_KEY", "")
            if resend_key:
                try:
                    user_resp = supabase.auth.admin.get_user_by_id(recruiter_id)
                    recruiter_email = user_resp.user.email if user_resp and user_resp.user else None
                    if recruiter_email:
                        emoji = {"interested": "✅", "need_more": "💬", "not_suitable": "❌"}.get(decision, "📋")
                        decision_label = {"interested": "Interested — please arrange an interview",
                                          "need_more": "Needs more information",
                                          "not_suitable": "Not suitable for this role"}.get(decision, decision)
                        app_url = os.environ.get("FRONTEND_URL", "https://eljefe.tech")
                        project_url = f"{app_url}/project/{project_id}" if project_id else app_url
                        html = f"""
<div style="font-family:-apple-system,sans-serif;background:#0d0d0d;color:#e2e8f0;padding:32px;max-width:520px;margin:0 auto;border-radius:12px">
  <img src="https://eljefe.tech/logo.png" alt="El Jefe" style="height:24px;margin-bottom:20px;display:block" />
  <h1 style="font-size:20px;font-weight:700;margin:0 0 16px">{emoji} Hiring Manager Decision</h1>
  <div style="background:#111111;border:1px solid #1e293b;border-radius:10px;padding:16px 20px;margin-bottom:20px">
    <p style="margin:0 0 6px;font-size:13px;color:#64748b;text-transform:uppercase;letter-spacing:1px;font-weight:600">Candidate</p>
    <p style="margin:0;font-size:16px;font-weight:700;color:#f1f5f9">{cand_name}</p>
    {f'<p style="margin:4px 0 0;font-size:13px;color:#475569">{proj_title}</p>' if proj_title else ''}
  </div>
  <div style="background:#111111;border:1px solid #1e293b;border-radius:10px;padding:16px 20px;margin-bottom:24px">
    <p style="margin:0 0 6px;font-size:13px;color:#64748b;text-transform:uppercase;letter-spacing:1px;font-weight:600">Decision</p>
    <p style="margin:0;font-size:15px;font-weight:600;color:#e2e8f0">{decision_label}</p>
    {f'<p style="margin:8px 0 0;font-size:12px;color:#64748b">From: {commenter_name}</p>' if commenter_name and commenter_name != "Hiring Manager" else ''}
  </div>
  <a href="{project_url}" style="display:inline-block;background:#81e4c4;color:#0d0d0d;padding:12px 24px;border-radius:8px;font-weight:700;font-size:13px;text-decoration:none">Open in El Jefe →</a>
</div>"""
                        import requests as _req2
                        _req2.post("https://api.resend.com/emails",
                            headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                            json={"from": "El Jefe AI <noreply@eljefe.ai>",
                                  "to": [recruiter_email],
                                  "subject": f"{emoji} {notif_title}",
                                  "html": html},
                            timeout=10,
                        )
                except Exception:
                    pass
        except Exception:
            pass

    return jsonify(row.data[0] if row.data else {"ok": True})


@app.route("/api/notifications", methods=["GET"])
def get_notifications():
    user_id = get_user(request)
    rows = supabase.table("notifications")\
        .select("*")\
        .eq("user_id", user_id)\
        .order("created_at", desc=True)\
        .limit(50)\
        .execute()
    return jsonify(rows.data or [])


@app.route("/api/notifications/mark-read", methods=["POST"])
def mark_notifications_read():
    user_id = get_user(request)
    body = request.json or {}
    ids = body.get("ids")  # list of ids, or omit to mark all read
    q = supabase.table("notifications").update({"is_read": True}).eq("user_id", user_id)
    if ids:
        q = q.in_("id", ids)
    q.execute()
    return jsonify({"ok": True})


@app.route("/api/projects/<project_id>/share-comments", methods=["GET"])
def get_share_comments(project_id):
    try:
        user_id = get_user(request)
    except ValueError:
        return jsonify({"error": "Unauthorized"}), 401

    # Verify ownership
    proj = supabase.table("projects").select("id").eq("id", project_id).eq("user_id", user_id).single().execute()
    if not proj.data:
        return jsonify({"error": "Not found"}), 404

    # Get all tokens for this project
    shares = supabase.table("project_shares").select("token").eq("project_id", project_id).execute()
    tokens = [s["token"] for s in (shares.data or [])]
    if not tokens:
        return jsonify([])

    comments = supabase.table("share_comments")\
        .select("*")\
        .in_("token", tokens)\
        .order("created_at", desc=False)\
        .execute()
    return jsonify(comments.data or [])


@app.route("/api/candidates/<candidate_id>/market-map", methods=["POST"])
def start_market_map(candidate_id):
    try:
        user_id = get_user(request)
    except ValueError:
        return jsonify({"error": "Unauthorized"}), 401

    cost = CREDIT_COSTS["market_map"]
    profile = supabase.table("profiles").select("credits").eq("id", user_id).single().execute()
    current = profile.data["credits"] if profile.data else 0
    if current < cost:
        return jsonify({"error": "Insufficient credits"}), 402

    cand = supabase.table("candidates").select("name, cv_text, assessment, gap_note, skills, source, linkedin_url").eq("id", candidate_id).single().execute()
    if not cand.data:
        return jsonify({"error": "Candidate not found"}), 404

    cv_text = (cand.data.get("cv_text") or "").strip()
    if not cv_text:
        # Build a minimal profile from stored fields when no CV is uploaded
        name = cand.data.get("name", "")
        parts = [f"Name: {name}"] if name else []
        if cand.data.get("assessment"):
            parts.append(f"Profile: {cand.data['assessment']}")
        if cand.data.get("gap_note"):
            parts.append(f"Notes: {cand.data['gap_note']}")
        skills = cand.data.get("skills") or []
        if isinstance(skills, list) and skills:
            parts.append(f"Skills: {', '.join(skills)}")
        cv_text = "\n".join(parts)
        if not cv_text:
            return jsonify({"error": "No profile data available for this candidate"}), 400

    # Use linkedin_url from DB first, then fall back to what the frontend passed
    body = request.get_json(silent=True) or {}
    linkedin_url = (cand.data.get("linkedin_url") or body.get("linkedin_url") or "").strip()

    supabase.table("profiles").update({"credits": current - cost}).eq("id", user_id).execute()

    from datetime import datetime, timezone
    job_id = str(uuid.uuid4())
    _mm_jobs[job_id] = {
        "status": "running", "log": [], "results": [],
    }
    # Persist the initial running state to Supabase immediately
    try:
        supabase.table("market_map_jobs").insert({
            "id": job_id,
            "user_id": user_id,
            "candidate_id": candidate_id,
            "status": "running",
            "log": [],
            "results": None,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "updated_at": datetime.now(timezone.utc).isoformat(),
        }).execute()
    except Exception:
        pass  # table may not exist yet; in-memory fallback
    threading.Thread(
        target=_run_market_map,
        args=(job_id, cv_text, cand.data.get("name", ""), linkedin_url, user_id, candidate_id),
        daemon=True,
    ).start()
    return jsonify({"job_id": job_id})


@app.route("/api/market-map/<job_id>", methods=["GET"])
def poll_market_map(job_id):
    # Fast path: check in-memory store first
    job = _mm_jobs.get(job_id)
    if job:
        return jsonify({"status": job["status"], "log": job["log"],
                        "results": job.get("results", []), "error": job.get("error")})
    # Fallback: query Supabase (survives Railway restarts)
    try:
        row = supabase.table("market_map_jobs").select("status,log,results,error")\
            .eq("id", job_id).single().execute()
        if row.data:
            return jsonify({
                "status": row.data.get("status", "error"),
                "log": row.data.get("log") or [],
                "results": row.data.get("results") or [],
                "error": row.data.get("error"),
            })
    except Exception:
        pass
    return jsonify({"error": "Job not found"}), 404


@app.route("/api/candidates/<candidate_id>/market-map/share", methods=["POST"])
def create_market_map_share(candidate_id):
    """Generate (or return existing) a shareable token for a candidate's market map results."""
    try:
        user_id = get_user(request)
    except ValueError:
        return jsonify({"error": "Unauthorized"}), 401

    cand = supabase.table("candidates").select("name, market_map_results, market_map_share_token")\
        .eq("id", candidate_id).eq("user_id", user_id).single().execute()
    if not cand.data:
        return jsonify({"error": "Candidate not found"}), 404
    if not cand.data.get("market_map_results"):
        return jsonify({"error": "No market map results yet"}), 400

    token = cand.data.get("market_map_share_token") or str(uuid.uuid4()).replace("-", "")
    if not cand.data.get("market_map_share_token"):
        supabase.table("candidates").update({"market_map_share_token": token})\
            .eq("id", candidate_id).execute()

    app_url = os.environ.get("FRONTEND_URL", "https://eljefe.tech")
    share_url = f"{app_url}/market-map/{token}"

    # Email the recruiter the link
    resend_key = os.environ.get("RESEND_API_KEY", "")
    if resend_key:
        try:
            import requests as _req
            user_resp = supabase.auth.admin.get_user_by_id(user_id)
            user_email = user_resp.user.email if user_resp and user_resp.user else None
            candidate_name = cand.data.get("name", "Candidate")
            results = cand.data.get("market_map_results") or []
            if user_email:
                rows_html = "".join(
                    f'<tr><td style="padding:8px 12px;color:#e2e8f0;font-size:13px">{j["company"]}</td>'
                    f'<td style="padding:8px 12px;color:#94a3b8;font-size:13px">{j["role"]}</td>'
                    f'<td style="padding:8px 12px;text-align:center"><span style="background:{"#166534" if j["fit_score"]>=70 else "#713f12"};'
                    f'color:{"#4ade80" if j["fit_score"]>=70 else "#fbbf24"};padding:2px 8px;border-radius:9999px;font-size:11px;font-weight:700">{j["fit_score"]}%</span></td></tr>'
                    for j in results[:5]
                )
                html = f"""
<div style="font-family:-apple-system,sans-serif;background:#0d0d0d;color:#e2e8f0;padding:32px;max-width:520px;margin:0 auto;border-radius:12px">
  <img src="https://eljefe.tech/logo.png" alt="El Jefe" style="height:24px;margin-bottom:20px;display:block" />
  <h1 style="font-size:20px;font-weight:700;margin:0 0 4px">🗺 Market Map — {candidate_name}</h1>
  <p style="margin:0 0 20px;color:#64748b;font-size:14px">{len(results)} roles found</p>
  <table style="width:100%;border-collapse:collapse;background:#111111;border:1px solid #1e293b;border-radius:10px;overflow:hidden;margin-bottom:24px">
    <thead><tr style="background:#0d0d0d;border-bottom:1px solid #1e293b">
      <th style="padding:8px 12px;text-align:left;font-size:11px;color:#64748b;text-transform:uppercase">Company</th>
      <th style="padding:8px 12px;text-align:left;font-size:11px;color:#64748b;text-transform:uppercase">Role</th>
      <th style="padding:8px 12px;text-align:center;font-size:11px;color:#64748b;text-transform:uppercase">Fit</th>
    </tr></thead>
    <tbody>{rows_html}</tbody>
  </table>
  <a href="{share_url}" style="display:inline-block;background:#81e4c4;color:#0d0d0d;padding:12px 24px;border-radius:8px;font-weight:700;font-size:13px;text-decoration:none">View full results →</a>
</div>"""
                _req.post("https://api.resend.com/emails",
                    headers={"Authorization": f"Bearer {resend_key}", "Content-Type": "application/json"},
                    json={"from": "El Jefe AI <noreply@eljefe.ai>",
                          "to": [user_email],
                          "subject": f"🗺 Market map — {candidate_name}",
                          "html": html},
                    timeout=10,
                )
        except Exception:
            pass

    return jsonify({"share_url": share_url, "token": token})


@app.route("/api/public/market-map/<token>", methods=["GET"])
def public_market_map(token):
    """Public endpoint — returns market map results by share token (no auth required)."""
    cand = supabase.table("candidates")\
        .select("name, market_map_results, market_map_updated_at")\
        .eq("market_map_share_token", token)\
        .single().execute()
    if not cand.data or not cand.data.get("market_map_results"):
        return jsonify({"error": "Not found"}), 404
    return jsonify({
        "candidate_name": cand.data["name"],
        "results": cand.data["market_map_results"],
        "updated_at": cand.data.get("market_map_updated_at"),
    })


@app.route("/api/market-map/<job_id>/draft-email", methods=["POST"])
def draft_market_email(job_id):
    try:
        user_id = get_user(request)
    except ValueError:
        return jsonify({"error": "Unauthorized"}), 401

    job = _mm_jobs.get(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    body = request.json or {}
    job_index = body.get("job_index", 0)
    results = job.get("results", [])
    if job_index >= len(results):
        return jsonify({"error": "Invalid job index"}), 400

    target = results[job_index]
    cv_text = job.get("cv_text", "")
    candidate_name = job.get("candidate_name", "the candidate")

    template_text = ""
    try:
        tmpl = supabase.table("user_templates").select("body").eq("user_id", user_id).eq("template_type", "email_outreach").single().execute()
        if tmpl.data:
            template_text = f"\n\nStyle guide (match this voice and tone):\n{tmpl.data['body']}"
    except Exception:
        pass

    import anthropic as _ant
    client = _ant.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
    resp = client.messages.create(
        model="claude-haiku-4-5",
        max_tokens=400,
        system=f"You are a recruiter writing a brief outreach email to a hiring manager about placing a candidate.{template_text}",
        messages=[{"role": "user", "content":
            f"Write a short recruiter outreach email (4-6 sentences, no subject line).\n\nCandidate: {candidate_name}\nTarget role: {target['role']} at {target['company']}\nWhy they fit: {target.get('reason', '')}\n\nCV excerpt:\n{cv_text[:800]}"
        }],
    )
    return jsonify({"email": resp.content[0].text})


if __name__ == "__main__":
    app.run(debug=True, port=8000)
