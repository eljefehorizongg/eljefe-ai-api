from __future__ import annotations

"""
Multi-board job search with recruitment-firm filtering.

Searches LinkedIn, SEEK, eFinancialCareers, Indeed, and Glassdoor using
DuckDuckGo site: queries (no API key required). Filters out recruiter/agency
postings so only direct-employer roles are returned.
"""

import json
import random
import re
import time
from datetime import datetime, timedelta

import requests
from dataclasses import dataclass, field

# ---------------------------------------------------------------------------
# Known recruitment agency domains and name fragments
# ---------------------------------------------------------------------------

RECRUITER_DOMAINS: frozenset[str] = frozenset({
    "hays.com", "hays.com.au", "hays.co.uk",
    "michaelpage.com", "michaelpage.com.au", "michaelpage.co.uk",
    "roberthalf.com", "roberthalf.com.au", "roberthalf.co.uk",
    "randstad.com", "randstad.com.au", "randstad.co.uk",
    "adecco.com", "adecco.com.au",
    "manpower.com", "manpower.com.au",
    "hudson.com", "hudsonrpo.com",
    "peoplebank.com.au",
    "chandlermacleod.com",
    "morganmckinley.com",
    "talentinternational.com",
    "ambition.com.au",
    "sixdegrees.com.au",
    "pagegroup.com",
    "kforce.com",
    "sthree.com",
    "badenoch.com", "badenochandclark.com",
    "selbyjennings.com",
    "cobaltrecruitment.com",
    "twentyrecruitment.com",
    "oakleafpartnership.com",
    "heidrick.com",
    "spencerstuart.com",
    "egonzehnder.com",
    "kornferry.com",
    "russellreynolds.com",
    "boyden.com",
    "searchquestinternational.com",
    "marcusevansg.com",
    "glocomms.com",
    "neilstewartassociates.co.uk",
    "dartrecruitment.com",
    "comprehendgroup.com",
    "theoperationsnetwork.com",
    "talentedge.co.uk",
    "efinancialcareers.com",   # keep as a source but flag recruiter posts within it
})

RECRUITER_NAME_FRAGMENTS: frozenset[str] = frozenset({
    "hays", "michael page", "robert half", "randstad", "adecco", "manpower",
    "hudson", "people bank", "chandler macleod", "morgan mckinley",
    "talent international", "ambition", "page group", "kforce", "sthree",
    "badenoch", "selby jennings", "cobalt", "twenty recruitment", "oakleaf",
    "heidrick", "spencer stuart", "egon zehnder", "korn ferry",
    "russell reynolds", "boyden", "glocomms",
})

RECRUITER_COMPANY_SIGNALS: tuple[str, ...] = (
    "recruitment", "recruiting", "recruiter", "executive search",
    "search & selection", "search and selection", "talent solutions",
    "staffing", "headhunt", "resourcing", "people solutions",
    "talent acquisition consultancy", "hr consulting",
)

RECRUITER_DESC_PHRASES: tuple[str, ...] = (
    "our client is", "on behalf of our client", "on behalf of a",
    "our client, a", "our client has", "confidential role",
    "confidential opportunity", "working with a leading",
    "partnering with a", "we are working with", "retained search",
    "exclusive mandate",
)

# All known job boards: name → DuckDuckGo site: pattern
JOB_BOARDS: dict[str, str] = {
    # ── Global ──────────────────────────────────────────────────
    "LinkedIn":              "linkedin.com/jobs",
    "eFinancialCareers":     "efinancialcareers.com/jobs",
    "Indeed":                "indeed.com/viewjob",
    "Glassdoor":             "glassdoor.com/job-listing",
    "SEEK":                  "seek.com.au/job",
    # ── Hong Kong ───────────────────────────────────────────────
    "Jobsdb":                "hk.jobsdb.com",
    "CTgoodjobs":            "ctgoodjobs.hk",
    "cpjobs":                "cpjobs.com",
    "JobMarket":             "jobmarket.com.hk",
    "eFinancialCareers HK":  "efinancialcareers.hk",
    "Indeed HK":             "indeed.hk",
    # ── Europe / Germany ────────────────────────────────────────
    "Stepstone":             "stepstone.de",
    "XING":                  "xing.com/jobs",
    "Monster DE":            "monster.de",
    "Indeed DE":             "indeed.de",
    "Eurojobs":              "eurojobs.com",
}

# RSS job feeds — {kw} is replaced with URL-encoded keywords at runtime.
# HK job boards (Jobsdb, Indeed HK) discontinued public RSS feeds.
# Add feeds here when new working URLs are discovered.
RSS_FEEDS: dict[str, str] = {
    # Example (SEEK Australia, works for "australia" region):
    # "SEEK RSS": "https://www.seek.com.au/api/chalice-search/v4/search?...",
}

# Default board list per region
BOARDS_BY_REGION: dict[str, list[str]] = {
    "hk":       ["LinkedIn", "Jobsdb", "eFinancialCareers HK", "CTgoodjobs",
                 "cpjobs", "Indeed HK", "JobMarket"],
    "europe":   ["LinkedIn", "eFinancialCareers", "Stepstone", "XING",
                 "Indeed DE", "Monster DE", "Eurojobs"],
    "australia":["LinkedIn", "SEEK", "eFinancialCareers", "Indeed", "Glassdoor"],
    "global":   ["LinkedIn", "eFinancialCareers", "SEEK", "Indeed", "Glassdoor"],
}

# Priority multiplier per board — high-signal boards get more results
BOARD_PRIORITY_MULT: dict[str, float] = {
    "LinkedIn":             1.5,
    "eFinancialCareers":    1.5,
    "eFinancialCareers HK": 1.5,
    "Jobsdb":               1.4,
    "Stepstone":            1.3,
    "XING":                 1.2,
    "CTgoodjobs":           1.0,
    "cpjobs":               1.0,
    "SEEK":                 1.0,
    "JobMarket":            0.9,
    "Indeed":               0.8,
    "Indeed HK":            0.8,
    "Indeed DE":            0.8,
    "Monster DE":           0.7,
    "Glassdoor":            0.6,
    "Eurojobs":             0.6,
}

# ── HK: Licensed bank career pages ──────────────────────────────────────────
# Locally-incorporated HK banks
HK_BANK_CAREER_DOMAINS: list[str] = [
    "careers.hangseng.com",
    "careers.hsbc.com.hk",
    "sc.com/hk",
    "bochk.com",
    "dbs.com/careers",
    "jobs.citi.com",
    "ocbc.com.hk",
    "winglung.com.hk",           # CMB Wing Lung Bank
    "dahsing.com",
    "chbank.com.hk",             # Chong Hing Bank
    "ncb.com.hk",                # Nanyang Commercial Bank
    "fubonbank.com.hk",
    "citicbankintl.com",         # China CITIC Bank International
    "za.bank",
    "mox.com",
    "livi.com.hk",
    "welab.co",
    "airstarbank.com",
    "antbank.hk",
    # International bank branches in HK
    "careers.jpmorgan.com",
    "goldmansachs.com/careers",
    "morganstanley.com/careers",
    "careers.db.com",
    "ubs.com/global/en/careers",
    "bnpparibas.com/en/careers",
    "ca-cib.com/en/careers",
    "careers.societegenerale.com",
    "ing.jobs",
    "jobs.statestreet.com",
    "mizuhogroup.com/careers",
    "mufg.jp/english/careers",
    "careers.smbc-group.com",
    "jobs.rbc.com",
    "natixis.com/careers",
]

# ── HK: Licensed insurer career pages ───────────────────────────────────────
HK_INSURANCE_CAREER_DOMAINS: list[str] = [
    "aia.com.hk",
    "fwd.com.hk",
    "manulife.com.hk",
    "axa.com.hk",
    "zurich.com.hk",
    "prudential.com.hk",
    "sunlife.com.hk",
    "generali.com.hk",
    "munichre.com/en/careers",
    "qbe.com/hk",
    "sompo.com.hk",
    "msig.com.hk",
    "chubb.com/hk",
    "bupa.com.hk",
    "boclife.com.hk",
    "hl-insurance.com",
    "dahsinginsurance.com",
    "chinalife.com.hk",
    "peak-re.com",
    "bluecross.com.hk",
    "cigna.com.hk",
    "bowtie.com.hk",
    "onedegree.hk",
    "hklife.com.hk",
    "swissre.com",
    "hannover-re.com",
    "fpinternational.com.hk",
    "awac.com",
    "ctflife.com.hk",
    "tahoelife.com.hk",
]

# Direct employer career page domains, keyed by industry keyword
DIRECT_CAREER_SITES: dict[str, list[str]] = {
    "banking": [
        "careers.db.com",
        "commerzbank.com",
        "goldmansachs.com/careers",
        "jpmorgan.com/global/careers",
        "ubs.com/global/en/careers",
        "barclays.com/careers",
        "hsbc.com/careers",
        "citigroup.com/global/en/careers",
        "bnpparibas.com/en/careers",
        "societegenerale.com/en/careers",
        "ing.jobs",
    ],
    "insurance": [
        "careers.allianz.com",
        "munichre.com/en/careers",
        "generali.com/careers",
        "zurich.com/en/careers",
        "axa.com/en/careers",
        "hannover-re.com/en/careers",
        "swissre.com/careers",
    ],
    "asset management": [
        "careers.dws.com",
        "blackrock.com/us/individual/about-us/careers",
        "vanguard.com/corporate/careers",
        "fidelity.com/about-fidelity/careers",
        "amundi.com/careers",
        "union-investment.de/karriere",
    ],
    "private equity": [
        "kkr.com/careers",
        "carlyle.com/careers",
        "bcpartners.com/careers",
        "apax.com/careers",
        "3i.com/careers",
    ],
    "technology": [
        "careers.google.com",
        "jobs.apple.com",
        "microsoft.com/en-us/careers",
        "amazon.jobs",
        "meta.com/careers",
        "sap.com/careers",
        "salesforce.com/company/careers",
    ],
    "consulting": [
        "mckinsey.com/careers",
        "bcg.com/careers",
        "bain.com/careers",
        "deloitte.com/global/en/careers",
        "pwc.com/careers",
        "ey.com/en_gl/careers",
        "kpmg.com/careers",
        "rolandberger.com/en/careers",
    ],
}

def detect_region(location: str) -> str:
    """
    Classify a free-text location string into a region key.
    Returns one of: 'hk', 'europe', 'australia', 'global'.
    """
    lc = location.lower()
    if any(w in lc for w in ("hong kong", "hongkong", "hksar", "kowloon", " hk")):
        return "hk"
    if lc in ("hk",):
        return "hk"
    if any(w in lc for w in (
        "germany", "deutschland", "berlin", "frankfurt", "munich", "münchen",
        "hamburg", "cologne", "düsseldorf", "netherlands", "amsterdam",
        "europe", "uk", "london", "paris", "france", "zurich", "switzerland",
        "austria", "vienna", "madrid", "spain", "italy", "milan", "stockholm",
        "sweden", "oslo", "norway", "denmark", "copenhagen", "brussels", "belgium",
        "luxembourg", "dublin", "ireland", "lisbon", "portugal",
    )):
        return "europe"
    if any(w in lc for w in ("sydney", "melbourne", "australia", "brisbane", "perth", "adelaide")):
        return "australia"
    return "global"


_BROWSER_HEADERS: dict[str, str] = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

@dataclass
class JobListing:
    title:        str
    company:      str
    location:     str
    url:          str
    description:  str
    board:        str
    posted_date:  str = ""
    salary_range: str = ""      # e.g. "HK$50k–80k/month" — extracted from description
    # Filled in later by the ranking pass
    industry:     str = ""
    fit_score:    int = 0
    match_reasons: list[str] = field(default_factory=list)
    gaps:          list[str] = field(default_factory=list)
    is_direct:    bool = True   # False → recruiter/agency posting


# ---------------------------------------------------------------------------
# Client
# ---------------------------------------------------------------------------

class JobBoardClient:
    def __init__(self, ddg_region: str = "wt-wt") -> None:
        self.ddg_region = ddg_region
        self._session = requests.Session()
        self._session.headers.update(_BROWSER_HEADERS)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def _ddg_text(self, query: str, max_results: int = 10) -> list:
        """
        Search DuckDuckGo via direct HTTP POST to html.duckduckgo.com — no primp,
        no Mullvad routing, no third-party search library required.

        Returns list of {title, href, body} dicts, same shape as duckduckgo_search.
        Falls back to the duckduckgo_search library only if direct HTTP fails.
        """
        import urllib.parse
        from bs4 import BeautifulSoup

        # ── Primary: DuckDuckGo Lite (GET, no bot-detection, no Mullvad) ────
        try:
            resp = self._session.get(
                "https://lite.duckduckgo.com/lite/",
                params={"q": query, "kl": self.ddg_region},
                timeout=15,
            )
            if resp.ok and "duckduckgo.com/l/" in resp.text:
                soup = BeautifulSoup(resp.text, "lxml")
                results: list[dict] = []
                rows = soup.find_all("tr")
                for i, row in enumerate(rows):
                    # Skip sponsored rows
                    if "result-sponsored" in (row.get("class") or []):
                        continue
                    a = row.find("a", href=True)
                    if not a or "duckduckgo.com/l/" not in a["href"]:
                        continue
                    href = a["href"]
                    if href.startswith("//"):
                        href = "https:" + href
                    qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                    href = urllib.parse.unquote(qs.get("uddg", [href])[0])
                    # Skip DDG ad redirects
                    if "duckduckgo.com/y.js" in href:
                        continue
                    title = a.get_text(strip=True)
                    # Snippet is in the immediately following tr
                    snippet = ""
                    if i + 1 < len(rows):
                        snippet = rows[i + 1].get_text(" ", strip=True)
                    results.append({"title": title, "href": href, "body": snippet})
                    if len(results) >= max_results:
                        break
                if results:
                    return results
        except Exception:
            pass

        # ── Fallback 1: html.duckduckgo.com POST ─────────────────────────────
        try:
            resp = self._session.post(
                "https://html.duckduckgo.com/html/",
                data={"q": query, "b": "", "kl": self.ddg_region},
                headers={
                    "Content-Type": "application/x-www-form-urlencoded",
                    "Referer": "https://duckduckgo.com/",
                    "Origin": "https://duckduckgo.com",
                },
                timeout=15,
                allow_redirects=True,
            )
            if resp.ok and "result__title" in resp.text:
                soup = BeautifulSoup(resp.text, "lxml")
                results = []
                for el in soup.select(".result"):
                    title_el = el.select_one(".result__title a")
                    snippet_el = el.select_one(".result__snippet")
                    if not title_el:
                        continue
                    href = title_el.get("href", "")
                    if "uddg=" in href:
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(href).query)
                        href = urllib.parse.unquote(qs.get("uddg", [href])[0])
                    if "duckduckgo.com/y.js" in href:
                        continue
                    results.append({
                        "title": title_el.get_text(strip=True),
                        "href": href,
                        "body": snippet_el.get_text(strip=True) if snippet_el else "",
                    })
                    if len(results) >= max_results:
                        break
                if results:
                    return results
        except Exception:
            pass

        # ── Fallback 2: duckduckgo_search library (may fail if Mullvad blocked) ──
        try:
            try:
                from ddgs import DDGS
            except ImportError:
                from duckduckgo_search import DDGS
            return DDGS().text(query, max_results=max_results) or []
        except Exception:
            return []

    def search_all(
        self,
        keywords: str,
        location: str = "",
        max_per_board: int = 10,
        boards: list[str] | None = None,
        region: str = "global",
        job_title: str = "",
    ) -> list[JobListing]:
        """
        Search every configured job board and return a de-duplicated list.

        keywords  — space-separated job titles / skills (e.g. "product manager fintech")
        location  — city / region string passed into each query (optional)
        region    — one of "hk", "europe", "australia", "global" — enables region-
                    specific sources (RSS feeds, etc.)
        job_title — candidate's actual job title; used as LinkedIn fallback when
                    keyword-based search returns 0 results
        """
        import urllib.parse as _up

        target_boards = boards or list(JOB_BOARDS.keys())
        results: list[JobListing] = []
        seen: set[str] = set()

        for board in target_boards:
            site = JOB_BOARDS.get(board)
            if not site:
                continue
            # Higher-signal boards get proportionally more results
            board_limit = max(3, round(max_per_board * BOARD_PRIORITY_MULT.get(board, 1.0)))

            # JobsDB HK: hit the SEEK JSON API directly (no Cloudflare)
            if board == "Jobsdb" and region == "hk":
                listings = self._search_jobsdb_api(keywords, location, board_limit)
                if listings:
                    print(f"  Jobsdb: {len(listings)} listing(s) via API", flush=True)
                else:
                    print("  Jobsdb: API returned 0 — falling back to DDG", flush=True)
                    listings = self._search_board(board, site, keywords, location, board_limit)
            else:
                listings = self._search_board(board, site, keywords, location, board_limit)

            for listing in listings:
                if listing.url not in seen:
                    seen.add(listing.url)
                    results.append(listing)
            time.sleep(2.0 + random.uniform(0.5, 1.5))  # polite delay + jitter

        # ── LinkedIn direct guest API (higher quality than DDG site: search) ──
        if "LinkedIn" in target_boards:
            li_limit = max(10, max_per_board * 2)
            # LinkedIn keyword matching is exact — long niche queries return nothing.
            # Cap at 3 words; if still 0 results, fall back to the candidate's job title.
            li_kw = " ".join(keywords.split()[:3])
            li_listings = self._search_linkedin_api(li_kw, location, limit=li_limit)
            if not li_listings and job_title and job_title.lower() not in li_kw.lower():
                print(f"  LinkedIn API: retrying with job title '{job_title}'", flush=True)
                li_listings = self._search_linkedin_api(job_title, location, limit=li_limit)
            for listing in li_listings:
                if listing.url not in seen:
                    seen.add(listing.url)
                    results.append(listing)
            time.sleep(1.5)

        # ── RSS feeds (structured XML, no rate limits) ───────────────────────
        if region == "hk":
            kw_encoded = _up.quote_plus(keywords)
            for feed_board, feed_tmpl in RSS_FEEDS.items():
                feed_url = feed_tmpl.format(kw=kw_encoded)
                rss = self._search_rss(feed_url, feed_board, location, limit=15)
                for listing in rss:
                    if listing.url not in seen:
                        seen.add(listing.url)
                        results.append(listing)
                time.sleep(1.0)

        # ── Fuzzy deduplication across all sources ───────────────────────────
        results = _fuzzy_dedupe(results)

        return results

    def filter_direct_employers(self, listings: list[JobListing]) -> list[JobListing]:
        """Return only listings that appear to be from direct employers (not agencies)."""
        direct = []
        for listing in listings:
            listing.is_direct = not self._is_recruiter(listing)
            if listing.is_direct:
                direct.append(listing)
        return direct

    # ------------------------------------------------------------------
    # Internal search
    # ------------------------------------------------------------------

    def _search_board(
        self,
        board: str,
        site: str,
        keywords: str,
        location: str,
        limit: int,
    ) -> list[JobListing]:
        query = f"site:{site} {keywords}"
        if location:
            query += f" {location}"
        # Nudge away from recruiter postings at query level
        query += ' -"staffing" -"recruitment agency" -"our client"'

        try:
            raw = self._ddg_text(query, max_results=limit)
        except Exception as exc:
            print(f"  ⚠  {board} search failed: {exc}", flush=True)
            return []

        listings: list[JobListing] = []
        for r in raw:
            url = r.get("href", "")
            if not url:
                continue

            # Skip job-board list/search pages — only individual job postings
            if not _is_job_url(url, board_search=True):
                continue

            snippet = r.get("body", "")
            raw_title = r.get("title", "")
            title, company = _parse_search_title(raw_title)

            # If the parsed title looks like a domain/brand not a job, clear it
            if not _looks_like_job_title(title):
                title = ""

            # High-confidence URL-based company extraction (before page scrape)
            # LinkedIn slugs are the most reliable source: -at-company-name-ID
            url_company = _company_from_linkedin_url(url) or _company_from_career_url(url)

            # Try to get a date from the DDG snippet before hitting the page
            snippet_date = _parse_date_from_snippet(snippet)

            # Enrich from the actual page — JSON-LD data takes priority
            page_company, page_desc, page_date, page_title = self._fetch_page(url)
            # Validate page_company — reject known false positives ("Early Career" etc.)
            page_company = _sanitise_company(page_company)

            # Priority: URL slug > validated page data > DDG title parse
            company     = url_company or page_company or _sanitise_company(company)
            title       = page_title   or title        # JSON-LD title > DDG title parse
            description = page_desc    or snippet
            posted_date = page_date    or snippet_date

            # Remaining fallbacks if still no company
            if not company:
                company = _extract_company_from_snippet(snippet)
            if not company:
                company = _company_from_career_url(url)

            clean_company = _sanitise_company(company) or "Unknown"
            listings.append(
                JobListing(
                    title=_clean_job_title(title or raw_title, clean_company),
                    company=clean_company,
                    location=location,
                    url=url,
                    description=description[:4000],
                    board=board,
                    posted_date=posted_date,
                    salary_range=_extract_salary(description),
                )
            )

        return listings

    # ------------------------------------------------------------------
    # LinkedIn guest API
    # ------------------------------------------------------------------

    def _search_linkedin_api(
        self,
        keywords: str,
        location: str,
        limit: int = 25,
    ) -> list[JobListing]:
        """Search LinkedIn via the public guest jobs API — no login, no API key.

        Endpoint: /jobs-guest/jobs/api/seeMoreJobPostings/search
        Returns HTML with <li class="base-card"> job cards.
        Each card is then enriched by fetching the individual job page (JSON-LD).
        """
        from bs4 import BeautifulSoup

        try:
            resp = self._session.get(
                "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
                params={
                    "keywords": keywords,
                    "location": location,
                    "start": 0,
                    "f_TPR": "r5184000",   # past 60 days
                },
                headers={"Accept-Language": "en-US,en;q=0.9"},
                timeout=20,
            )
        except Exception as exc:
            print(f"  ⚠  LinkedIn API request failed: {exc}", flush=True)
            return []

        if not resp.ok:
            print(f"  ⚠  LinkedIn API: HTTP {resp.status_code}", flush=True)
            return []

        # Empty result: LinkedIn returns "<!DOCTYPE html>\n\n<!---->" (≤50 chars)
        # when no jobs match. Try again with first 2 keywords only.
        # Empty result on page 0: retry with first 2 keywords only
        if "base-card" not in resp.text:
            short_kw = " ".join(keywords.split()[:2])
            if short_kw != keywords:
                print(f"  LinkedIn API: no results for full query — retrying with '{short_kw}'", flush=True)
                try:
                    resp = self._session.get(
                        "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
                        params={"keywords": short_kw, "location": location,
                                "start": 0, "f_TPR": "r5184000"},
                        headers={"Accept-Language": "en-US,en;q=0.9"},
                        timeout=20,
                    )
                except Exception:
                    return []
            if "base-card" not in resp.text:
                print("  LinkedIn API: 0 results", flush=True)
                return []

        listings: list[JobListing] = []
        first_page_html = resp.text

        # Paginate: start=0 already fetched above; continue with 25, 50
        for page_num, (start, page_html) in enumerate(
            [(0, first_page_html)] +
            [(s, None) for s in [25, 50]]
        ):
            if page_html is None:
                # Fetch subsequent pages
                time.sleep(0.5)
                try:
                    pr = self._session.get(
                        "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search",
                        params={"keywords": keywords, "location": location,
                                "start": start, "f_TPR": "r5184000"},
                        headers={"Accept-Language": "en-US,en;q=0.9"},
                        timeout=20,
                    )
                except Exception:
                    break
                if not pr.ok or "base-card" not in pr.text:
                    break
                page_html = pr.text

            soup = BeautifulSoup(page_html, "lxml")
            cards_this_page = 0

            for card in soup.select(".base-card"):
                try:
                    urn    = card.get("data-entity-urn", "")
                    job_id = urn.split(":")[-1] if ":" in urn else ""
                    if not job_id:
                        continue

                    title_el = card.select_one(".base-search-card__title")
                    comp_el  = card.select_one(".base-search-card__subtitle")
                    time_el  = card.select_one("time")

                    title   = title_el.get_text(strip=True) if title_el else ""
                    company = comp_el.get_text(strip=True)  if comp_el  else ""
                    posted  = time_el.get("datetime", "")   if time_el  else ""

                    if not title:
                        continue

                    job_url = f"https://www.linkedin.com/jobs/view/{job_id}/"
                    company = _sanitise_company(company)

                    # Enrich with full description from the individual job page
                    page_company, page_desc, page_date, page_title = self._fetch_page(job_url)
                    page_company = _sanitise_company(page_company)

                    description = page_desc or ""
                    final_company = page_company or company or "Unknown"
                    final_title   = _clean_job_title(page_title or title, final_company)
                    listings.append(JobListing(
                        title       = final_title,
                        company     = final_company,
                        location    = location,
                        url         = job_url,
                        description = description[:4000],
                        board       = "LinkedIn",
                        posted_date = page_date or posted,
                        salary_range= _extract_salary(description),
                    ))

                    cards_this_page += 1
                    if len(listings) >= limit:
                        break

                    time.sleep(0.6)   # polite per-listing delay

                except Exception:
                    continue

            if cards_this_page == 0 or len(listings) >= limit:
                break

        print(f"  LinkedIn API: {len(listings)} listing(s)", flush=True)
        return listings

    # ------------------------------------------------------------------
    # JobsDB HK — SEEK JSON API (bypasses Cloudflare HTML page)
    # ------------------------------------------------------------------

    def _search_jobsdb_api(
        self,
        keywords: str,
        location: str,
        limit: int = 15,
    ) -> list[JobListing]:
        """Query the SEEK/JobsDB JSON search API directly.

        JobsDB HK runs on SEEK infrastructure. The internal chalice-search
        API returns structured JSON and has no Cloudflare challenge — unlike
        the HTML page which triggers a JS challenge every time.
        """
        params = {
            "siteKey": "HK-Main",
            "sourcesystem": "houston",
            "keywords": keywords,
            "location": "Hong Kong",
            "pageSize": min(limit, 30),
            "page": 1,
            "locale": "en-HK",
        }
        url = "https://api.seek.com.hk/chalice-search/v4/search"
        headers = {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                          "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
            "Accept": "application/json, text/plain, */*",
            "Referer": "https://hk.jobsdb.com/",
            "seek-request-brand": "jobsdb",
            "seek-request-country": "HK",
        }
        try:
            resp = self._session.get(url, params=params, headers=headers, timeout=15)
            if not resp.ok:
                return []
            data = resp.json()
        except Exception:
            return []

        jobs = data.get("data", [])
        listings: list[JobListing] = []
        for job in jobs[:limit]:
            try:
                title   = job.get("title", "")
                company = (job.get("advertiser") or {}).get("description", "") or "Unknown"
                job_id  = str(job.get("id", ""))
                job_url = job.get("jobUrl") or (f"https://hk.jobsdb.com/job/{job_id}" if job_id else "")
                bullets = job.get("bulletPoints") or []
                desc    = job.get("teaser") or (" · ".join(bullets) if bullets else "")
                posted  = (job.get("listingDate") or "")[:10]

                if not title or not job_url:
                    continue

                listings.append(JobListing(
                    title        = _clean_job_title(title, _sanitise_company(company)),
                    company      = _sanitise_company(company) or "Unknown",
                    location     = location,
                    url          = job_url,
                    description  = desc[:4000],
                    board        = "Jobsdb",
                    posted_date  = posted,
                    salary_range = _extract_salary(desc),
                ))
            except Exception:
                continue

        return listings

    # ------------------------------------------------------------------
    # RSS feed reader
    # ------------------------------------------------------------------

    def _search_rss(
        self,
        feed_url: str,
        board: str,
        location: str,
        limit: int = 15,
    ) -> list[JobListing]:
        """Parse a standard RSS 2.0 job feed into JobListing objects.

        Each RSS <item> maps to: title, link/guid, description, pubDate.
        HTML tags in descriptions are stripped automatically.
        """
        import xml.etree.ElementTree as ET
        from bs4 import BeautifulSoup as _BS
        import urllib.parse

        try:
            resp = self._session.get(feed_url, timeout=15)
            if not resp.ok:
                print(f"  ⚠  {board} RSS: HTTP {resp.status_code}", flush=True)
                return []
            root = ET.fromstring(resp.content)
        except Exception as exc:
            print(f"  ⚠  {board} RSS failed: {exc}", flush=True)
            return []

        listings: list[JobListing] = []

        for item in root.findall(".//item")[:limit]:
            title   = (item.findtext("title")       or "").strip()
            url     = (item.findtext("link")        or
                       item.findtext("guid")        or "").strip()
            snippet = (item.findtext("description") or "").strip()
            pubdate = (item.findtext("pubDate")     or "").strip()

            if not title or not url:
                continue

            # Strip HTML tags from snippet
            clean = _BS(snippet, "lxml").get_text(" ", strip=True)

            # Company: try snippet pattern, then "(Company Name)" suffix in title
            company = _extract_company_from_snippet(clean)
            if not company:
                m = re.search(r'\(([A-Z][A-Za-z0-9 &\-\.]{2,50})\)\s*$', title)
                if m:
                    company = m.group(1).strip()

            # Clean title — remove trailing "(Company)" suffix
            clean_title = re.sub(r'\s*\([^)]{3,60}\)\s*$', '', title).strip()

            posted_iso = _parse_date_from_snippet(pubdate)

            listings.append(JobListing(
                title       = clean_title or title,
                company     = _sanitise_company(company) or "Unknown",
                location    = location,
                url         = url,
                description = clean[:4000],
                board       = board,
                posted_date = posted_iso,
                salary_range= _extract_salary(clean),
            ))

        print(f"  {board}: {len(listings)} listing(s)", flush=True)
        return listings

    # ------------------------------------------------------------------
    # Recruiter detection
    # ------------------------------------------------------------------

    def _is_recruiter(self, listing: JobListing) -> bool:
        company_lc = listing.company.lower()
        url_lc = listing.url.lower()
        desc_lc = listing.description.lower()

        # Domain match
        for domain in RECRUITER_DOMAINS:
            if domain in url_lc:
                # eFinancialCareers hosts both direct and agency jobs — don't
                # reject based on domain alone; fall through to other checks.
                if domain == "efinancialcareers.com":
                    break
                return True

        # Known firm name
        for fragment in RECRUITER_NAME_FRAGMENTS:
            if fragment in company_lc:
                return True

        # Generic company-name signals
        if any(sig in company_lc for sig in RECRUITER_COMPANY_SIGNALS):
            return True

        # Description phrases indicating the poster is acting for a client
        if any(phrase in desc_lc for phrase in RECRUITER_DESC_PHRASES):
            return True

        return False

    # ------------------------------------------------------------------
    # Recency filter
    # ------------------------------------------------------------------

    def filter_recent(
        self,
        listings: list[JobListing],
        days: int = 60,
        keep_undated: bool = True,
    ) -> list[JobListing]:
        """Return only listings posted within `days` days.

        keep_undated=True (default) keeps listings whose date could not be
        detected — they pass through so we don't silently drop fresh postings
        that simply don't expose a date. Set to False for stricter filtering.
        """
        cutoff = datetime.utcnow() - timedelta(days=days)
        recent: list[JobListing] = []
        removed = 0
        undated = 0
        for listing in listings:
            if not listing.posted_date:
                undated += 1
                if keep_undated:
                    recent.append(listing)
                continue
            try:
                dt = datetime.strptime(listing.posted_date[:10], "%Y-%m-%d")
                if dt >= cutoff:
                    recent.append(listing)
                else:
                    removed += 1
            except (ValueError, TypeError):
                if keep_undated:
                    recent.append(listing)
        if removed:
            print(
                f"  Removed {removed} listing(s) older than {days} days"
                + (f" ({undated} undated kept)" if undated and keep_undated else ""),
                flush=True,
            )
        return recent

    # ------------------------------------------------------------------
    # Direct company career page search
    # ------------------------------------------------------------------

    def search_direct_careers(
        self,
        industry_keywords: list[str],
        job_title: str,
        location: str = "",
        region: str = "global",
        max_results: int = 12,
    ) -> list[JobListing]:
        """
        Search major employer career pages directly using DuckDuckGo site: queries.
        industry_keywords should map to keys in DIRECT_CAREER_SITES.
        When region='hk', HK-specific bank/insurer lists are used instead.
        """
        results: list[JobListing] = []
        seen: set[str] = set()

        for keyword in industry_keywords:
            # Region-aware site selection
            if region == "hk":
                if keyword in ("banking", "finance"):
                    sites = HK_BANK_CAREER_DOMAINS
                elif keyword == "insurance":
                    sites = HK_INSURANCE_CAREER_DOMAINS
                else:
                    sites = DIRECT_CAREER_SITES.get(keyword, [])
            else:
                sites = DIRECT_CAREER_SITES.get(keyword, [])

            if not sites:
                continue
            for site in sites[:8]:  # top 8 sites per industry
                # Add job-page signals so DDG surfaces actual postings, not homepages
                query = f'site:{site} {job_title}'
                if location:
                    query += f" {location}"
                query += ' ("apply" OR "vacancy" OR "job description" OR "responsibilities")'
                try:
                    raw = self._ddg_text(query, max_results=4)
                except Exception:
                    time.sleep(0.5)
                    continue

                for r in raw:
                    url = r.get("href", "")
                    if not url or url in seen:
                        continue

                    # Skip homepages, news pages, and shallow landing pages
                    if not _is_job_url(url, board_search=False):
                        continue

                    seen.add(url)

                    snippet = r.get("body", "")
                    raw_title = r.get("title", "")
                    title, company = _parse_search_title(raw_title)

                    # Discard if the title looks like a domain or company brand, not a job
                    if not _looks_like_job_title(title):
                        title = ""   # let page title override below

                    # High-confidence URL-based company extraction
                    url_company = _company_from_linkedin_url(url) or _company_from_career_url(url)

                    snippet_date = _parse_date_from_snippet(snippet)
                    page_company, page_desc, page_date, page_title = self._fetch_page(url)
                    page_company = _sanitise_company(page_company)

                    company = url_company or page_company or _sanitise_company(company)
                    title   = page_title   or title
                    # Fallback chain: snippet text → domain root
                    if not company:
                        company = _extract_company_from_snippet(snippet)
                    if not company:
                        domain_root = site.split(".")[0].replace("careers", "").strip("-")
                        company = domain_root.title()

                    # Skip if we still can't determine any job title
                    if not (title or raw_title).strip():
                        continue

                    results.append(JobListing(
                        title=title or raw_title,
                        company=_sanitise_company(company) or "Unknown",
                        location=location,
                        url=url,
                        description=(page_desc or snippet)[:4000],
                        board="Direct",
                        posted_date=page_date or snippet_date,
                        is_direct=True,  # career pages are always direct employer
                    ))

                time.sleep(0.5)
                if len(results) >= max_results:
                    break
            if len(results) >= max_results:
                break

        return results[:max_results]

    # ------------------------------------------------------------------
    # Page fetching
    # ------------------------------------------------------------------

    def _fetch_page(self, url: str) -> tuple[str, str, str, str]:
        """Fetch a job page and extract structured data.

        Returns (company, description_text, posted_date_iso, job_title).
        All fields default to '' on failure. The 4th field (job_title) is only
        populated when a JobPosting JSON-LD block is found — otherwise use the
        DDG-snippet-parsed title as the primary.
        """
        try:
            resp = self._session.get(url, timeout=8, allow_redirects=True)
            if resp.status_code != 200:
                return "", "", "", ""

            try:
                from bs4 import BeautifulSoup
            except ImportError:
                return "", "", "", ""

            soup = BeautifulSoup(resp.text, "html.parser")

            # ── JSON-LD pass (before stripping scripts) ──────────────────
            # JobPosting schema is the most reliable source for company + title + date.
            posted_date = ""
            ld_company  = ""
            ld_title    = ""
            for script in soup.find_all("script", type="application/ld+json"):
                try:
                    data = json.loads(script.string or "")
                    for item in (data if isinstance(data, list) else [data]):
                        if str(item.get("@type", "")).lower() != "jobposting":
                            continue
                        # Date
                        dp = item.get("datePosted") or item.get("dateCreated")
                        if dp:
                            posted_date = str(dp)[:10]
                        # Company from hiringOrganization
                        org = item.get("hiringOrganization", {})
                        if isinstance(org, dict):
                            ld_company = str(org.get("name", ""))[:120]
                        elif isinstance(org, str):
                            ld_company = org[:120]
                        # Job title from JobPosting
                        ld_title = str(
                            item.get("title", "") or item.get("name", "")
                        )[:200]
                        break  # first JobPosting wins
                except Exception:
                    pass
                if ld_company:
                    break

            # ── Fallback date sources ─────────────────────────────────────
            if not posted_date:
                time_el = soup.find("time", attrs={"datetime": True})
                if time_el:
                    posted_date = str(time_el.get("datetime", ""))[:10]
            if not posted_date:
                meta = soup.find("meta", attrs={"property": "article:published_time"})
                if meta:
                    posted_date = str(meta.get("content", ""))[:10]

            for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
                tag.decompose()

            # ── Company: JSON-LD wins; CSS selectors as fallback ──────────
            company = ld_company
            if not company:
                for selector in [
                    '[itemprop="hiringOrganization"]',
                    '[data-automation="advertiser-name"]',   # SEEK
                    '.jobs-unified-top-card__company-name',  # LinkedIn
                    '[class*="company-name"]',
                    '[class*="employer-name"]',
                    '[class*="companyName"]',
                    '[class*="employerName"]',
                ]:
                    el = soup.select_one(selector)
                    if el:
                        text = el.get_text(strip=True)
                        if text:
                            company = text[:120]
                            break

            # ── Main description text ─────────────────────────────────────
            main = soup.find("main") or soup.find("article") or soup.body
            raw_text = main.get_text(separator="\n", strip=True) if main else ""
            clean = re.sub(r"\n{3,}", "\n\n", raw_text)
            return company, clean[:4000], posted_date, ld_title

        except Exception:
            return "", "", "", ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _parse_date_from_snippet(text: str) -> str:
    """
    Extract a best-guess ISO posting date (YYYY-MM-DD) from a DDG snippet.
    Returns '' if nothing is found.
    """
    now = datetime.utcnow()
    text_lc = text.lower()

    # "X minutes/hours ago" → today
    if re.search(r"\d+\s+(minute|hour)s?\s+ago", text_lc):
        return now.strftime("%Y-%m-%d")

    # "X days ago"
    m = re.search(r"(\d+)\s+day[s]?\s+ago", text_lc)
    if m:
        return (now - timedelta(days=int(m.group(1)))).strftime("%Y-%m-%d")

    # "X weeks ago"
    m = re.search(r"(\d+)\s+week[s]?\s+ago", text_lc)
    if m:
        return (now - timedelta(weeks=int(m.group(1)))).strftime("%Y-%m-%d")

    # "X months ago"
    m = re.search(r"(\d+)\s+month[s]?\s+ago", text_lc)
    if m:
        return (now - timedelta(days=int(m.group(1)) * 30)).strftime("%Y-%m-%d")

    # Explicit ISO date in snippet
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    if m:
        return m.group(1)

    return ""


# Pre-compiled regexes for _parse_search_title — kept at module level for speed
_BOARD_SUFFIX_RE = re.compile(
    r'\s*[|–—-]\s*(?:'
    r'LinkedIn|SEEK|Indeed|eFinancialCareers|Glassdoor|Jobsdb|JobsDB|'
    r'CTgoodjobs|JobMarket|cpjobs|Jobs\.hk|JobMarket\.com\.hk|'
    r'Stepstone|XING|Monster|Eurojobs|Reed|TotalJobs|ZipRecruiter|'
    r'Robert\s+Half|Hays|Michael\s+Page|Ambition|Hudson'
    r')\b.*$',
    re.IGNORECASE,
)
_DATE_SUFFIX_RE = re.compile(
    r'\s*[-–—]\s*(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\w*\.?\s+\d{4}\s*$'
    r'|\s*[-–—]\s*\d{4}\s*$',
    re.IGNORECASE,
)
_JOBS_IN_RE = re.compile(r'\s+[Jj]obs?\s+in\s+.+$', re.IGNORECASE)
# Locations / noise that should never be treated as a company name
_FAKE_COMPANY_RE = re.compile(
    r'^(?:\d+|\d+\s+\w+\s+ago|Hong\s+Kong|Singapore|London|Sydney|'
    r'New\s+York|NYC|Tokyo|Shanghai|Shenzhen|Beijing|Melbourne)',
    re.IGNORECASE,
)

# Non-job path segments (news, about pages, homepages etc.)
_NON_JOB_PATH_RE = re.compile(
    r'/(?:news|press|media|blog|article|insight|about|contact|privacy|terms|'
    r'cookie|sitemap|home|index|search|category|tag|product|service|'
    r'en/?$|zh/?$|zh-hant/?$|zh-hans/?$)',
    re.IGNORECASE,
)
# Path suffix meaning "list of jobs" on a job board (not an individual posting)
_LIST_PAGE_RE = re.compile(
    r'/[a-z][a-z0-9-]*-jobs(?:/|$)|'   # e.g. /Sun-Life-jobs/in-Hong-Kong
    r'/jobs[/-]in-|'                     # /jobs-in-hong-kong
    r'/(?:search|browse|find|results)(?:\?|/|$)',
    re.IGNORECASE,
)
# URL patterns that confirm an individual job posting
_JOB_DETAIL_RE = re.compile(
    r'/(?:job|jobs|vacancy|vacancies|opening|position|apply|career)s?[-/]\d+|'
    r'/job[-_]?detail/|'
    r'/jobs/view/|'
    r'/viewjob[?]|'
    r'[?&](?:jk|jobId|job_id|jobID|vacancyId|position_id)=|'
    r'/\d{5,}(?:[/?]|$)|'   # 5+ digit ID in path = almost certainly an individual posting
    r'\.id\d+(?:[/?]|$)',    # eFinancialCareers .id12345 suffix
    re.IGNORECASE,
)


def _is_job_url(url: str, board_search: bool = False) -> bool:
    """Heuristic: does this URL look like an individual job posting (not a list page)?

    board_search=True applies stricter checks for job-board URLs where list pages
    are common (Jobsdb, LinkedIn, eFinancialCareers…).
    """
    try:
        from urllib.parse import urlparse
        parsed = urlparse(url)
        path   = parsed.path.rstrip("/")

        # Depth < 2 = homepage or 1-level landing page → not a job
        # Exception: depth-1 URLs with a strong job-detail signal
        # (e.g. eFinancialCareers .id<digits> suffix)
        depth = len([p for p in path.split("/") if p])
        if depth < 2 and not _JOB_DETAIL_RE.search(url):
            return False

        # Definitely a list page (category pages, /jobs-in-*, /search/browse)
        if _LIST_PAGE_RE.search(url):
            return False

        # Known non-job path segments (news, about, etc.)
        if _NON_JOB_PATH_RE.search(path):
            return False

        # For job-board searches we additionally require a job-detail signal
        # (helps filter eFinancialCareers /jobs/Title category pages that
        # don't match _LIST_PAGE_RE).
        if board_search and not _JOB_DETAIL_RE.search(url):
            return False

    except Exception:
        pass
    return True


def _clean_job_title(title: str, company: str = "") -> str:
    """Strip LinkedIn-style noise from job titles.

    Handles patterns like:
      "Databricks hiring Solutions Architect (Hong-Kong)"  → "Solutions Architect"
      "HSBC hiring Risk Manager in Hong Kong, Hong Kong"   → "Risk Manager"
    """
    if not title:
        return title
    # Strip "Company hiring Role" prefix — company-specific first, then generic
    if company:
        pfx = f"{company} hiring "
        if title.lower().startswith(pfx.lower()):
            title = title[len(pfx):]
    # Generic "Anything hiring Role" (up to 60-char company name)
    m = re.match(r'^.{2,60}\s+hiring\s+(.+)$', title, re.IGNORECASE)
    if m:
        title = m.group(1)
    # Strip trailing location noise: " in City, Country", "(City-Country)", ", City"
    title = re.sub(r'\s+in\s+[A-Z][A-Za-z\s,]{3,40}$', '', title)
    title = re.sub(r'\s*\([A-Za-z][A-Za-z\s,\-]{2,30}\)\s*$', '', title)
    title = re.sub(r',\s+[A-Z][A-Za-z\s]{2,25}$', '', title)
    return title.strip()


def _looks_like_job_title(text: str) -> bool:
    """Return False if text is clearly a domain name, company homepage title, or garbage."""
    if not text:
        return False
    # Contains a TLD fragment → likely a domain/URL bleed
    if re.search(r'\b\.(com|hk|net|org|io|co|gov)\b', text, re.IGNORECASE):
        return False
    # Very short or pure number
    if len(text.strip()) < 4:
        return False
    # "Insurance for Individuals | AXA Hong Kong" — HTML page <title> format
    if " | " in text and len(text) > 35:
        return False
    return True


_INVALID_COMPANY_NAMES: frozenset = frozenset({
    "early career", "full time", "part time", "contract", "freelance",
    "internship", "intern", "graduate", "entry level", "mid level",
    "senior level", "unknown", "job", "jobs", "career", "careers",
    "hiring", "apply", "n/a", "na", "none", "",
})


def _sanitise_company(name: str) -> str:
    """Return name if it looks like a real company, else empty string."""
    if not name:
        return ""
    if name.lower().strip() in _INVALID_COMPANY_NAMES:
        return ""
    if len(name.strip()) < 2:
        return ""
    return name


_KNOWN_ACRONYMS: frozenset = frozenset({
    "aia", "axa", "aig", "aig", "bnp", "bny", "cbre", "cib", "csc",
    "db", "dbs", "dxc", "emf", "fwd", "gc", "hsbc", "hk", "ibm",
    "icbc", "ing", "jp", "jll", "kpmg", "llp", "mufg", "nbk",
    "ocbc", "pwc", "sc", "smbc", "ubs",
})


def _slug_to_name(slug: str) -> str:
    """Convert a hyphenated URL slug to a readable company name.
    Known acronyms are uppercased; everything else is title-cased.
    """
    words = slug.lower().split("-")
    return " ".join(w.upper() if w in _KNOWN_ACRONYMS else w.title() for w in words)


def _company_from_linkedin_url(url: str) -> str:
    """Extract company from a LinkedIn job URL slug.

    LinkedIn job URLs follow the pattern:
      /jobs/view/{job-title-slug}-at-{company-slug}-{numeric-id}
    e.g. /jobs/view/compliance-analyst-at-hsbc-bank-4123456789
    """
    m = re.search(
        r'/jobs/view/[^/]+-at-([a-z0-9][a-z0-9-]*?)-(\d{6,})(?:/|$)',
        url, re.IGNORECASE,
    )
    if m:
        return _slug_to_name(m.group(1))
    return ""


def _extract_company_from_snippet(snippet: str) -> str:
    """Try to pull an employer name from a DDG search-result snippet.

    DDG snippets often read like "Senior Risk Manager at HSBC Bank Group. Apply…"
    or "Company: Standard Chartered. 5+ years experience required…"
    """
    # Pattern 1: "Title at Company Name" — most common for individual job results
    m = re.search(
        r'\bat\s+([A-Z][A-Za-z0-9\s&\-\.]{2,50}?)(?:\s*[-|,\.\n]|$)',
        snippet,
    )
    if m:
        name = m.group(1).strip()
        if name and not _FAKE_COMPANY_RE.match(name):
            return name
    # Pattern 2: "Company: Name" / "Employer: Name"
    m = re.search(
        r'(?:company|employer|organisation|organization)\s*[:\-]\s*([A-Za-z][^,\n\.\;]{2,60})',
        snippet, re.IGNORECASE,
    )
    if m:
        return m.group(1).strip(" .")
    return ""


def _company_from_career_url(url: str) -> str:
    """Derive a company name hint from a career-site subdomain.

    e.g. careers.hsbc.com → HSBC, jobs.sc.com → SC
    Only fires when the subdomain is a well-known career prefix — avoids false
    positives for job-board domains like hk.jobsdb.com.
    """
    try:
        from urllib.parse import urlparse
        host = urlparse(url).netloc.lower()
        for prefix in ("careers.", "jobs.", "apply.", "work.", "recruitment.", "talent."):
            if host.startswith(prefix):
                core = host[len(prefix):].split(".")[0]   # e.g. "hsbc"
                # Skip if it looks like a job board (jobsdb, linkedin, seek…)
                if any(b in core for b in ("jobsdb", "linkedin", "seek", "indeed",
                                           "glassdoor", "jobmarket", "ctgood", "cpjob")):
                    break
                return core.upper() if len(core) <= 5 else core.title()
    except Exception:
        pass
    return ""


_SALARY_RE = re.compile(
    r'(?:'
    # HK$50k / HK$50,000 – HK$80k per month  (upper bound may also have HK$)
    r'HK\$\s*[\d,]+(?:\.\d+)?[kKmM]?'
    r'(?:\s*[-–—to]+\s*(?:HK\$\s*)?[\d,]+(?:\.\d+)?[kKmM]?)?'
    r'(?:\s*(?:/|per\s+)\s*(?:month|yr|year|annum|pa|p\.a\.))?'
    r'|'
    # HKD 600,000 p.a.
    r'HKD\s*[\d,]+(?:\.\d+)?[kKmM]?'
    r'(?:\s*[-–—to]+\s*(?:HKD\s*)?[\d,]+[kKmM]?)?'
    r'(?:\s*(?:per\s+)?(?:month|yr|year|annum|pa|p\.a\.))?'
    r')',
    re.IGNORECASE,
)


def _extract_salary(text: str) -> str:
    """Return the first salary mention found in text, or ''."""
    if not text:
        return ""
    m = _SALARY_RE.search(text)
    return m.group(0).strip() if m else ""


def _fuzzy_dedupe(listings: list[JobListing]) -> list[JobListing]:
    """Remove near-duplicate listings (same role posted on multiple boards).

    Two listings are considered duplicates when:
    - Title similarity > 85 %  AND
    - Company similarity > 80 % (or exact string match after normalisation)

    The first occurrence (highest-priority board) is kept.
    """
    from difflib import SequenceMatcher

    def sim(a: str, b: str) -> float:
        return SequenceMatcher(None, a.lower().strip(), b.lower().strip()).ratio()

    def company_match(a: str, b: str) -> bool:
        """True if two company names refer to the same organisation."""
        a, b = a.lower().strip(), b.lower().strip()
        if a == b:
            return True
        # One is a prefix of the other (e.g. "HSBC" vs "HSBC Bank Group")
        short, long = (a, b) if len(a) <= len(b) else (b, a)
        if short and long.startswith(short):
            return True
        return sim(a, b) > 0.80

    def title_match(a: str, b: str) -> bool:
        """True if two job titles are the same posting, not just same seniority."""
        a_lc, b_lc = a.lower().strip(), b.lower().strip()
        if a_lc == b_lc:
            return True
        ratio = sim(a_lc, b_lc)
        # Require stricter match when titles differ significantly in length —
        # avoids merging "VP Compliance" with "AVP Compliance" (different roles)
        len_ratio = min(len(a_lc), len(b_lc)) / max(len(a_lc), len(b_lc)) if max(len(a_lc), len(b_lc)) else 1
        threshold = 0.97 if len_ratio < 0.95 else 0.88
        return ratio > threshold

    kept: list[JobListing] = []
    for candidate in listings:
        is_dup = False
        for existing in kept:
            if title_match(candidate.title, existing.title) and company_match(
                candidate.company, existing.company
            ):
                is_dup = True
                break
        if not is_dup:
            kept.append(candidate)
    return kept


def _parse_search_title(raw: str) -> tuple[str, str]:
    """
    Parse DDG result title strings into (job_title, company).

    Handles formats like:
      'Senior Risk Manager - HSBC | Jobsdb'
      'Compliance Manager at Standard Chartered - LinkedIn'
      'Risk Manager Jobs in Hong Kong - Mar 2026 | Jobsdb'
    Returns (cleaned_title, company_or_empty).
    """
    # 1. Strip board name suffixes (catches all known job boards)
    raw = _BOARD_SUFFIX_RE.sub("", raw)
    # 2. Strip trailing date noise ("- Mar 2026", "- 2025")
    raw = _DATE_SUFFIX_RE.sub("", raw)
    # 3. Strip "Jobs in <Location>" list-page noise
    raw = _JOBS_IN_RE.sub("", raw)
    # 4. Clean up stray separators left at the edges
    raw = raw.strip(" |–—-").strip()

    # 5. Try "Title - Company" split; reject if company looks like a city/date/number
    if " - " in raw:
        title, company = raw.split(" - ", 1)
        title, company = title.strip(), company.strip()
        if company and not _FAKE_COMPANY_RE.match(company):
            return title, company

    # 6. Try "Title at Company" pattern
    m = re.search(r'\s+at\s+(.+)$', raw, re.IGNORECASE)
    if m:
        return raw[:m.start()].strip(), m.group(1).strip()

    return raw.strip(), ""
