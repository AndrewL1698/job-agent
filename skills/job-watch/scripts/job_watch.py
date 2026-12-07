#!/usr/bin/env python3
"""job-watch: find fresh internships on companies' own job feeds. Standard library only.

Polls the public job-board APIs of the companies on a watch list (Greenhouse, Lever,
Ashby, SmartRecruiters), plus open data feeds (Kadoa's quant jobs file and Getro-powered
VC portfolio boards). It keeps only internships that fit the user's tracks, terms and
locations, ranks them (NYC first, freshest first, roles missing from the big GitHub lists
first), and remembers what it has already shown.

  job_watch.py sync     build the watch list and the "crowded" set from the big lists
  job_watch.py poll     check every watched company and feed; report new matches
  job_watch.py show     list unhandled matches from earlier polls, best first
  job_watch.py mark     --key K --status opened|skipped|applied
  job_watch.py add      --url <any Greenhouse/Lever/Ashby/SmartRecruiters URL>

Workspace: --workspace, else $JOB_AGENT_HOME, else ~/.job-agent. Settings: the `watch:`
block of profile/preferences.yaml (every key optional). State lives in state/watch/.
Only public, documented job-board endpoints and public pages are read, at a polite rate.
"""

from __future__ import annotations

import argparse
import concurrent.futures as cf
import datetime as dt
import html
import json
import os
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "job-gate" / "scripts"))
try:
    import prefs_yaml  # noqa: E402
except Exception:  # pragma: no cover - the plugin always ships it
    prefs_yaml = None

UTC = dt.timezone.utc
UA = "job-agent-watch/0.1 (personal job search; polite polling)"

DEFAULTS = {
    "tracks": ["swe", "ml", "pm"],
    "terms": ["Summer 2027"],
    "max_age_days": 21,
    "top": 25,
    "workers": 8,
    "sources": ["simplify", "vanshb03", "kadoa", "getro"],
    "getro_boards": ["jobs.lererhippeau.com", "jobs.primary.vc", "jobs.greycroft.com", "jobs.technyc.org"],
    "getro_queries": ["internship", "intern 2027", "software engineer intern",
                      "machine learning intern", "product manager intern"],
    "extra_companies": [],
    "exclude_companies": [],
}

LIST_URLS = {
    "simplify": "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json",
    "vanshb03": "https://raw.githubusercontent.com/vanshb03/Summer2027-Internships/dev/.github/scripts/listings.json",
}
KADOA_URL = "https://raw.githubusercontent.com/kadoa-org/quant-jobs/main/public/data/jobs.json"


# --------------------------------------------------------------------------- HTTP

_USE_CURL = False


def fetch(url: str, timeout: int = 25) -> tuple[int, str]:
    """GET a URL. Returns (status, body). Falls back to curl when Python has no CA bundle."""
    global _USE_CURL
    if not _USE_CURL:
        req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json, text/html"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, ""
        except urllib.error.URLError as e:
            if isinstance(e.reason, ssl.SSLError) or "CERTIFICATE" in str(e.reason).upper():
                _USE_CURL = True
            else:
                return 0, ""
        except Exception:
            return 0, ""
    try:
        p = subprocess.run(["curl", "-sS", "-L", "--max-time", str(timeout), "-A", UA,
                            "-w", "\n%{http_code}", url], capture_output=True, text=True, timeout=timeout + 10)
        body, _, code = p.stdout.rpartition("\n")
        return int(code or 0), body
    except Exception:
        return 0, ""


def fetch_json(url: str, timeout: int = 25):
    status, body = fetch(url, timeout)
    if status != 200 or not body:
        return status, None
    try:
        return status, json.loads(body)
    except ValueError:
        return status, None


# --------------------------------------------------------------------------- ATS URLs

_ATS_RX = [
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/([A-Za-z0-9_.-]+)(?:/jobs/(\d+))?", re.I)),
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_app\?(?:[^#]*&)?for=([A-Za-z0-9_.-]+)(?:[^#]*&token=(\d+))?", re.I)),
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_board\?(?:[^#]*&)?for=([A-Za-z0-9_.-]+)", re.I)),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/([A-Za-z0-9_.-]+)(?:/jobs/(\d+))?", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([^/?#]+)(?:/([0-9a-f]{8}-[0-9a-f-]{27}))?", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([^/?#]+)(?:/([0-9a-f]{8}-[0-9a-f-]{27}))?", re.I)),
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/([^/?#]+)(?:/(\d{6,}))?", re.I)),
]
_BAD_SLUGS = {"embed", "jobs", "v1", "oneclick-ui", "api", "search", "careers", "job_app", "job_board"}


def parse_ats(url: str):
    """Return (ats, slug, job_id or None) for a URL on a supported job board, else None."""
    if not url:
        return None
    if "jobs.eu.lever.co" in url:  # EU-hosted Lever accounts are outside a US search
        return None
    for ats, rx in _ATS_RX:
        m = rx.search(url)
        if m:
            slug = urllib.parse.unquote(m.group(1)).strip()
            if not slug or slug.lower() in _BAD_SLUGS:
                continue
            job = m.group(2) if m.lastindex and m.lastindex >= 2 else None
            if ats == "greenhouse" and not job:
                g = re.search(r"[?&]gh_jid=(\d+)", url)
                job = g.group(1) if g else None
            return ats, slug, job
    return None


def company_key(ats: str, slug: str) -> str:
    return f"{ats}:{slug.lower()}"


def job_key(ats: str, slug: str, job_id) -> str:
    return f"{ats}:{slug.lower()}:{str(job_id).lower()}"


# --------------------------------------------------------------------------- text helpers

_CO_STOP = {"inc", "llc", "ltd", "corp", "corporation", "co", "the", "company", "technologies", "group", "holdings"}


def norm_company(name: str) -> str:
    words = re.sub(r"[^a-z0-9]+", " ", (name or "").lower()).split()
    return " ".join(w for w in words if w not in _CO_STOP)


def norm_title(title: str) -> str:
    t = re.sub(r"\(.*?\)", " ", (title or "").lower())
    t = re.sub(r"\b20\d\d\b|\bsummer\b|\bintern(ship)?s?\b|\bco-?op\b", " ", t)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", t).split())


def to_iso(value) -> str | None:
    """Epoch seconds, epoch ms or an ISO string -> ISO UTC string."""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
            v = float(value)
            if v > 1e12:
                v /= 1000.0
            return dt.datetime.fromtimestamp(v, UTC).isoformat(timespec="seconds")
        s = str(value).strip().replace("Z", "+00:00")
        d = dt.datetime.fromisoformat(s) if "T" in s or "-" in s[:10] else None
        if d is None:
            return None
        if d.tzinfo is None:
            d = d.replace(tzinfo=UTC)
        return d.astimezone(UTC).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return None


def age_days(iso: str | None, now: dt.datetime) -> float | None:
    if not iso:
        return None
    try:
        return max(0.0, (now - dt.datetime.fromisoformat(iso)).total_seconds() / 86400.0)
    except ValueError:
        return None


# --------------------------------------------------------------------------- classification

_INTERN_RX = re.compile(r"\bintern(s|ship|ships)?\b|\bco-?op\b|\bapprentice", re.I)
_GRAD_ONLY_RX = re.compile(r"\bph\.?\s?d\b|\bdoctoral\b|\bmba\b|\bmaster['’]?s\b|\bpost-?doc", re.I)
_UNDERCLASS_RX = re.compile(r"sophomore|freshm[ae]n|first[- ]year|second[- ]year|\bexplore\b|discovery|"
                            r"early insight|externship|underclass|\bstep\b|fellowship", re.I)

_PM_RX = re.compile(r"product manag|\bapm\b|product management|product owner|program manag", re.I)
_ML_RX = re.compile(r"machine learning|\bml\b|\bai\b|artificial intelligence|data scien|applied scien|"
                    r"research (engineer|scientist)|deep learning|computer vision|\bnlp\b|\bllms?\b|"
                    r"reinforcement learning|\bmlops\b|gen ?ai|generative|perception|robot learning", re.I)
_QUANT_RX = re.compile(r"\bquant|quantitative|\btrad(er|ing)\b", re.I)
_SWE_RX = re.compile(r"software|\bswe\b|\bsde\b|developer|back[- ]?end|front[- ]?end|full[- ]?stack|"
                     r"\bmobile\b|\bios\b|android|\bweb\b|infrastructure|platform|devops|\bsre\b|"
                     r"site reliability|data engineer|security engineer|cloud engineer|embedded software|"
                     r"firmware|computer science|product engineer|forward deployed|\bcoding\b|programm", re.I)
_WEAK_SWE_RX = re.compile(r"\bengineer(ing)?\b|\btechnolog(y|ist)\b|\btech\b", re.I)
_NONTECH_RX = re.compile(r"mechanical|\bcivil\b|electrical|chemical|manufactur|industrial|structural|aerospace|"
                         r"process engineer|quality|hardware|facilit|environmental|biomedical|\bfield\b|sales|"
                         r"marketing|financ|accounting|legal|recruit|talent|\bpeople\b|\bhr\b|design|operations|"
                         r"audit|editorial|communications|business develop|customer|support|supply chain|"
                         r"construction|clinical|\btax\b|real estate|banking|content|social media|brand|"
                         r"procurement|analyst|solutions engineer|sales engineer|technician|mfg|packaging|"
                         r"validation|test engineer|rf |optical|materials|mining|energy|\bcfd\b|\bfea\b|\bcae\b|casting|"
                         r"value engineering|application engineer", re.I)
_CORE_TECH_RX = re.compile(r"engineer|developer|scien|research|software|\bswe\b|\bsde\b|programm|"
                           r"machine learning|\bml\b|product manag|\bapm\b", re.I)
_NOT_COLLEGE_RX = re.compile(r"high school|p-tech|\bk-12\b|pre-college", re.I)


def classify_track(title: str) -> str | None:
    """'swe', 'ml', 'swe+ml', 'pm', 'quant' or None for a role title."""
    t = title or ""
    if _NONTECH_RX.search(t) and not _CORE_TECH_RX.search(t):
        return None  # "Product Marketing Intern - AI": the AI is the topic, not the job
    if _PM_RX.search(t) and not _SWE_RX.search(t):
        return "pm"
    ml, swe = bool(_ML_RX.search(t)), bool(_SWE_RX.search(t))
    if _QUANT_RX.search(t) and not (ml or swe):
        return "quant"
    if ml and swe:
        return "swe+ml"
    if ml:
        return "ml"
    if swe:
        return "swe"
    if _WEAK_SWE_RX.search(t) and not _NONTECH_RX.search(t):
        return "swe"
    return None


def track_allowed(track: str | None, tracks: list[str]) -> bool:
    if not track:
        return False
    return any(part in tracks for part in track.split("+"))


_SEASONS = ("summer", "fall", "autumn", "winter", "spring")


def term_ok(title: str, terms: list[str]) -> tuple[bool, str]:
    """Drop titles naming a year or season outside the wanted terms ("Summer 2027")."""
    t = (title or "").lower()
    allowed_years = {y for term in terms for y in re.findall(r"20\d\d", term)}
    allowed_seasons = {s for term in terms for s in _SEASONS if s in term.lower()}
    if "autumn" in t:
        t = t.replace("autumn", "fall")
    years = set(re.findall(r"\b(20\d\d)\b", t))
    years |= {"20" + y for y in re.findall(r"\b20\d\d\s*[/-]\s*(\d\d)\b", t)}
    if years and allowed_years and not (years & allowed_years):
        return False, "term: " + "/".join(sorted(years))
    seasons = {s for s in _SEASONS if re.search(rf"\b{s}\b", t)}
    if seasons and allowed_seasons and not (seasons & allowed_seasons):
        return False, "term: " + "/".join(sorted(seasons))
    return True, ""


_NYC_RX = re.compile(r"\bnew york(,?\s*(ny|new york|united states|usa|us)\b| city\b)|^\s*new york\s*$|\bnyc\b|"
                     r"manhattan|brooklyn|\bqueens\b|\bbronx\b|staten island|long island city", re.I)
_NYC_AREA_RX = re.compile(r"jersey city|hoboken|newark|new jersey|,\s*nj\b|\bnj\b|stamford|greenwich|norwalk|"
                          r"white plains|westchester|long island|armonk|yonkers|tarrytown|purchase, ny|"
                          r"princeton|edison|morristown|parsippany|new haven|\bct\b|connecticut", re.I)
_BOSTON_RX = re.compile(r"boston|cambridge, ma|somerville|,\s*ma\b|massachusetts", re.I)
_SF_CHI_RX = re.compile(r"san francisco|bay area|palo alto|mountain view|menlo park|sunnyvale|san jose|oakland|"
                        r"redwood city|san mateo|santa clara|cupertino|chicago", re.I)
_BIG_RX = re.compile(r"philadelphia|washington|\bd\.?c\.?\b|arlington|seattle|bellevue|redmond|los angeles|"
                     r"santa monica|austin|denver|atlanta|miami|dallas|houston|pittsburgh|baltimore", re.I)
_REMOTE_RX = re.compile(r"\bremote\b|anywhere|distributed", re.I)
_US_STRONG_RX = re.compile(r"united states|\busa\b|\bu\.s\.|\bus\b", re.I)
_US_RX = re.compile(r"united states|\busa\b|\bu\.s\.|\bus\b|,\s*(a[klrz]|c[aot]|d[ce]|fl|ga|hi|i[adln]|k[sy]|la|"
                    r"m[adeinost]|n[cdehjmvy]|o[hkr]|pa|ri|s[cd]|t[nx]|ut|v[at]|w[aivy])\b", re.I)
_NON_US_RX = re.compile(r"india|bengaluru|bangalore|hyderabad|pune|gurugram|chennai|mumbai|united kingdom|\buk\b|"
                        r"london|england|canada|toronto|vancouver|montreal|ontario|germany|berlin|munich|france|"
                        r"paris|ireland|dublin|singapore|australia|sydney|melbourne|japan|tokyo|china|shanghai|"
                        r"beijing|israel|tel aviv|netherlands|amsterdam|spain|madrid|barcelona|poland|warsaw|"
                        r"brazil|são paulo|sao paulo|mexico|switzerland|zurich|sweden|stockholm|hong kong|korea|"
                        r"seoul|taiwan|philippines|argentina|colombia|portugal|lisbon|italy|milan|romania|"
                        r"ukraine|emea|apac|latam|europe|czech|prague|denmark|copenhagen|norway|finland|"
                        r"austria|vienna|belgium|greece|turkey|uae|dubai|saudi|egypt|nigeria|kenya|"
                        r"south africa|vietnam|thailand|malaysia|indonesia|new zealand|chile|peru|costa rica|\babroad\b", re.I)

LOC_TIERS = [("nyc", 30, _NYC_RX), ("nyc-area", 22, _NYC_AREA_RX), ("boston", 14, _BOSTON_RX),
             ("sf/chicago", 12, _SF_CHI_RX), ("big-city", 10, _BIG_RX)]


def location_tier(locations: list[str], remote: bool = False) -> tuple[str | None, int]:
    """Best location tier for a job, or (None, 0) when every location is outside the US."""
    locs = [str(x) for x in (locations or []) if x]
    text = " | ".join(locs)
    if not text.strip():
        return ("remote", 20) if remote else ("unknown", 4)
    us_parts, any_us_signal = [], False
    for part in re.split(r"\s*[|;]\s*|\s+or\s+", text):
        if not part.strip():
            continue
        named_us = bool(_US_RX.search(part)) or any(rx.search(part) for _, _, rx in LOC_TIERS)
        strong_us = bool(_US_STRONG_RX.search(part)) or bool(_NYC_RX.search(part))
        if _NON_US_RX.search(part) and not strong_us:
            continue
        any_us_signal = any_us_signal or named_us
        us_parts.append(part)
    if not us_parts:
        return None, 0
    joined = " | ".join(us_parts)
    for name, score, rx in LOC_TIERS:
        if rx.search(joined):
            return name, score
    if remote or _REMOTE_RX.search(joined):
        return "remote", 20
    return ("us", 6) if any_us_signal else ("unknown", 4)


def evaluate(post: dict, cfg: dict, now: dt.datetime) -> tuple[bool, str]:
    """Decide if a normalized posting is a wanted internship. Returns (ok, reason-if-dropped)."""
    title = post.get("title") or ""
    if not (post.get("intern_type") or _INTERN_RX.search(title)):
        return False, "not an internship"
    if _GRAD_ONLY_RX.search(title):
        return False, "PhD/MBA/Master's only"
    if _NOT_COLLEGE_RX.search(title):
        return False, "not for college students"
    ok, why = term_ok(title, cfg["terms"])
    if not ok:
        return False, why
    track = classify_track(title)
    if not track_allowed(track, cfg["tracks"]):
        return False, "track"
    tier, _ = location_tier(post.get("locations") or [], post.get("remote", False))
    if tier is None:
        return False, "outside the US"
    age = age_days(post.get("published"), now)
    if age is not None and age > cfg["max_age_days"]:
        return False, "older than max_age_days"
    excl = {norm_company(c) for c in cfg.get("exclude_companies") or []}
    if norm_company(post.get("company", "")) in excl:
        return False, "excluded company"
    return True, ""


def score_post(post: dict, now: dt.datetime) -> tuple[int, list[str]]:
    flags = []
    tier, loc_score = location_tier(post.get("locations") or [], post.get("remote", False))
    age = age_days(post.get("published"), now)
    fresh = 5.0 if age is None else max(0.0, 20.0 - 1.5 * age)
    niche = 0 if post.get("crowded") else 15
    if post.get("source", "").startswith("getro"):
        niche += 5
        flags.append("VC portfolio")
    if not post.get("crowded"):
        flags.append("not on big lists")
    if _UNDERCLASS_RX.search(post.get("title", "")):
        flags.append("underclass/early program?")
        niche += 5
    track = classify_track(post.get("title", ""))
    t = post.get("title", "")
    if track and not (_SWE_RX.search(t) or _ML_RX.search(t) or _PM_RX.search(t) or _QUANT_RX.search(t)):
        flags.append("generic engineering title")
        niche -= 12
    if track == "swe+ml":
        flags.append("mixed SWE/ML")
    if track == "pm" and re.search(r"program manag", post.get("title", ""), re.I):
        flags.append("program manager")
    if re.search(r"\bco-?op\b", post.get("title", ""), re.I):
        flags.append("co-op")
    if tier == "remote" and not post.get("locations"):
        flags.append("remote, country unclear")
    if post.get("applied_company"):
        flags.append("applied here before")
    return int(round(loc_score + fresh + niche)), flags


# --------------------------------------------------------------------------- normalizers


def _post(**kw) -> dict:
    base = {"key": "", "ats": "", "slug": "", "company": "", "title": "", "url": "", "locations": [],
            "remote": False, "published": None, "intern_type": False, "source": ""}
    base.update(kw)
    return base


def norm_greenhouse(slug: str, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("jobs") or []:
        loc = (j.get("location") or {}).get("name") or ""
        out.append(_post(key=job_key("greenhouse", slug, j.get("id")), ats="greenhouse", slug=slug,
                         company=j.get("company_name") or slug, title=html.unescape(j.get("title") or ""),
                         url=j.get("absolute_url") or "", locations=[loc] if loc else [],
                         remote=bool(_REMOTE_RX.search(loc)),
                         published=to_iso(j.get("first_published") or j.get("updated_at")),
                         source="greenhouse"))
    return out


def norm_lever(slug: str, data: list) -> list[dict]:
    out = []
    for j in data or []:
        cat = j.get("categories") or {}
        locs = [x for x in (cat.get("allLocations") or [cat.get("location")]) if x]
        if j.get("country") and locs:
            locs = [f"{x}, US" if j["country"] == "US" else f"{x} (abroad)" for x in locs]
        out.append(_post(key=job_key("lever", slug, j.get("id")), ats="lever", slug=slug, company=slug,
                         title=j.get("text") or "", url=j.get("hostedUrl") or "", locations=locs,
                         remote=(j.get("workplaceType") == "remote"), published=to_iso(j.get("createdAt")),
                         intern_type="intern" in str(cat.get("commitment") or "").lower(), source="lever"))
    return out


def norm_ashby(slug: str, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("jobs") or []:
        if j.get("isListed") is False:
            continue
        locs = [j.get("location") or ""] + [x.get("location") or "" for x in j.get("secondaryLocations") or []]
        country = (((j.get("address") or {}).get("postalAddress") or {}).get("addressCountry") or "")
        locs = [x for x in locs if x]
        if country and locs:
            us = country.strip().lower() in ("united states", "usa", "us", "united states of america")
            locs[0] = f"{locs[0]}, US" if us else f"{locs[0]} (abroad)"
        out.append(_post(key=job_key("ashby", slug, j.get("id")), ats="ashby", slug=slug, company=slug,
                         title=j.get("title") or "", url=j.get("jobUrl") or "", locations=locs,
                         remote=bool(j.get("isRemote")), published=to_iso(j.get("publishedAt")),
                         intern_type=(j.get("employmentType") == "Intern"), source="ashby"))
    return out


def norm_smartrecruiters(slug: str, data: dict) -> list[dict]:
    out = []
    for j in (data or {}).get("content") or []:
        loc = j.get("location") or {}
        parts = [loc.get("city"), loc.get("region"), (loc.get("country") or "").upper()]
        locs = [", ".join(p for p in parts if p)] if any(parts) else []
        if locs and (loc.get("country") or "").lower() not in ("us", ""):
            locs = [f"{locs[0]} (abroad)"]
        out.append(_post(key=job_key("smartrecruiters", slug, j.get("id")), ats="smartrecruiters", slug=slug,
                         company=((j.get("company") or {}).get("name") or slug).strip(), title=j.get("name") or "",
                         url=f"https://jobs.smartrecruiters.com/{slug}/{j.get('id')}", locations=locs,
                         remote=bool(loc.get("remote")), published=to_iso(j.get("releasedDate")),
                         intern_type=((j.get("typeOfEmployment") or {}).get("id") == "intern"),
                         source="smartrecruiters"))
    return out


def _key_for_url(url: str, fallback: str) -> tuple[str, str, str]:
    parsed = parse_ats(url)
    if parsed and parsed[2]:
        return job_key(*parsed), parsed[0], parsed[1]
    return fallback, "", ""


def norm_kadoa(data: list) -> list[dict]:
    out = []
    for j in data or []:
        url = j.get("applyUrl") or j.get("url") or ""
        key, ats, slug = _key_for_url(url, f"kadoa:{j.get('id')}")
        intern = str(j.get("seniorityLevel") or "").lower() == "intern"
        out.append(_post(key=key, ats=ats, slug=slug, company=j.get("firmName") or "", title=j.get("jobTitle") or "",
                         url=url, locations=list(j.get("locations") or []),
                         remote=str(j.get("workMode") or "") == "remote",
                         published=to_iso(j.get("datePosted") or j.get("dateAdded")), intern_type=intern,
                         source="kadoa"))
    return out


_NEXT_RX = re.compile(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', re.S)


def norm_getro(board: str, page_html: str) -> list[dict]:
    m = _NEXT_RX.search(page_html or "")
    if not m:
        return []
    try:
        found = json.loads(m.group(1))["props"]["pageProps"]["initialState"]["jobs"]["found"]
    except (ValueError, KeyError, TypeError):
        return []
    out = []
    for j in found or []:
        url = j.get("url") or ""
        key, ats, slug = _key_for_url(url, f"getro:{j.get('id')}")
        out.append(_post(key=key, ats=ats, slug=slug, company=(j.get("organization") or {}).get("name") or "",
                         title=j.get("title") or "", url=url, locations=list(j.get("locations") or []),
                         remote=(j.get("workMode") == "remote"), published=to_iso(j.get("createdAt")),
                         source=f"getro:{board}"))
    return out


# --------------------------------------------------------------------------- workspace state


def workspace(arg: str | None) -> Path:
    return Path(arg or os.environ.get("JOB_AGENT_HOME") or "~/.job-agent").expanduser()


def load_cfg(ws: Path, prefs: str | None = None) -> dict:
    cfg = dict(DEFAULTS)
    path = Path(prefs).expanduser() if prefs else ws / "profile" / "preferences.yaml"
    if prefs_yaml and path.exists():
        try:
            data = prefs_yaml.load(path) or {}
        except Exception:
            data = {}
        watch = data.get("watch") or {}
        if isinstance(watch, dict):
            cfg.update({k: v for k, v in watch.items() if v not in (None, "")})
        if "terms" not in watch:
            wa = (data.get("work_authorization") or {}) if isinstance(data.get("work_authorization"), dict) else {}
            if wa.get("target_terms"):
                cfg["terms"] = wa["target_terms"]
    for k in ("tracks", "terms", "sources", "getro_boards", "getro_queries", "extra_companies", "exclude_companies"):
        if isinstance(cfg.get(k), str):
            cfg[k] = [cfg[k]]
    cfg["tracks"] = [str(t).lower() for t in cfg["tracks"]]
    return cfg


def _state(ws: Path) -> Path:
    d = ws / "state" / "watch"
    d.mkdir(parents=True, exist_ok=True)
    return d


def read_json(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, sort_keys=True))
    tmp.replace(path)


def load_applied(path: str | None) -> tuple[set, set]:
    """Tracker rows -> ({(company, title)}, {company}). Accepts dicts, lists, or {"values": [...]}."""
    pairs, companies = set(), set()
    if not path:
        return pairs, companies
    data = read_json(Path(path).expanduser(), [])
    for row in data if isinstance(data, list) else []:
        if isinstance(row, dict) and "values" in row:
            row = row["values"]
        if isinstance(row, dict):
            co = row.get("company") or row.get("Company") or ""
            ti = row.get("position") or row.get("role") or row.get("title") or row.get("Position") or ""
        elif isinstance(row, (list, tuple)) and row:
            co, ti = str(row[0]), str(row[1]) if len(row) > 1 else ""
        else:
            continue
        if co:
            companies.add(norm_company(co))
            pairs.add((norm_company(co), norm_title(ti)))
    return pairs, companies


# --------------------------------------------------------------------------- commands


def add_company(companies: dict, url_or_key: str, source: str, name: str = "") -> bool:
    parsed = parse_ats(url_or_key)
    if not parsed:
        return False
    ats, slug, _ = parsed
    key = company_key(ats, slug)
    entry = companies.get(key)
    if entry is None:
        companies[key] = {"ats": ats, "slug": slug, "name": name or slug, "sources": [source],
                          "added": dt.datetime.now(UTC).date().isoformat(), "fails": 0, "dead": False}
        return True
    if source not in entry["sources"]:
        entry["sources"].append(source)
    if entry.get("dead") and source != "auto":
        entry["dead"], entry["fails"] = False, 0
    if name and entry.get("name") == entry.get("slug"):
        entry["name"] = name
    return False


def cmd_sync(args) -> int:
    ws = workspace(args.workspace)
    cfg = load_cfg(ws, args.prefs)
    st = _state(ws)
    companies = read_json(st / "companies.json", {})
    crowd = {"keys": [], "titles": [], "updated": dt.datetime.now(UTC).isoformat(timespec="seconds")}
    added = 0
    cutoff = time.time() - 400 * 86400
    for name in ("simplify", "vanshb03"):
        if name not in cfg["sources"]:
            continue
        status, data = fetch_json(LIST_URLS[name], timeout=120)
        if not isinstance(data, list):
            print(f"{name}: could not read the list (HTTP {status})")
            continue
        n = 0
        for x in data:
            url, co, ti = x.get("url") or "", x.get("company_name") or "", x.get("title") or ""
            crowd["titles"].append(f"{norm_company(co)}|{norm_title(ti)}")
            parsed = parse_ats(url)
            if parsed and parsed[2]:
                crowd["keys"].append(job_key(*parsed))
            recent = float(x.get("date_posted") or 0) >= cutoff
            if parsed and (x.get("active") or recent):
                added += add_company(companies, url, name, co)
            n += 1
        print(f"{name}: {n} listings read")
    for board in cfg["getro_boards"] if "getro" in cfg["sources"] else []:
        for q in cfg["getro_queries"]:
            status, body = fetch(f"https://{board}/jobs?q={urllib.parse.quote(q)}")
            for p in norm_getro(board, body):
                if p["ats"]:
                    added += add_company(companies, p["url"], f"getro:{board}", p["company"])
            time.sleep(1.0)
    pairs_file = args.applied
    if pairs_file:
        data = read_json(Path(pairs_file).expanduser(), [])
        for row in data if isinstance(data, list) else []:
            vals = row.get("values") if isinstance(row, dict) else row
            for v in vals if isinstance(vals, list) else (vals.values() if isinstance(vals, dict) else []):
                if isinstance(v, str) and "http" in v:
                    added += add_company(companies, v, "tracker")
    for url in cfg.get("extra_companies") or []:
        added += add_company(companies, str(url), "config")
    crowd["keys"] = sorted(set(crowd["keys"]))
    crowd["titles"] = sorted(set(crowd["titles"]))
    write_json(st / "companies.json", companies)
    write_json(st / "crowd.json", crowd)
    by_ats = {}
    for c in companies.values():
        if not c.get("dead"):
            by_ats[c["ats"]] = by_ats.get(c["ats"], 0) + 1
    print(f"watch list: {sum(by_ats.values())} companies ({', '.join(f'{k} {v}' for k, v in sorted(by_ats.items()))}); "
          f"{added} new this sync")
    print(f"crowded set: {len(crowd['keys'])} job ids, {len(crowd['titles'])} company+title pairs")
    return 0


_BOARD_URL = {
    "greenhouse": "https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
    "lever": "https://api.lever.co/v0/postings/{slug}?mode=json",
    "ashby": "https://api.ashbyhq.com/posting-api/job-board/{slug}",
    "smartrecruiters": "https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100&offset={offset}",
}
_NORMALIZE = {"greenhouse": norm_greenhouse, "lever": norm_lever, "ashby": norm_ashby,
              "smartrecruiters": norm_smartrecruiters}


def poll_company(entry: dict) -> tuple[int, list[dict]]:
    ats, slug = entry["ats"], entry["slug"]
    q = urllib.parse.quote(slug, safe="")
    if ats == "smartrecruiters":
        posts, offset = [], 0
        while offset < 500:
            status, data = fetch_json(_BOARD_URL[ats].format(slug=q, offset=offset))
            if status != 200 or not isinstance(data, dict):
                return status, posts
            posts += norm_smartrecruiters(slug, data)
            offset += 100
            if offset >= int(data.get("totalFound") or 0):
                break
        return 200, posts
    status, data = fetch_json(_BOARD_URL[ats].format(slug=q))
    if status != 200 or data is None:
        return status, []
    posts = _NORMALIZE[ats](slug, data)
    if entry.get("name") and entry["name"] != slug:
        for p in posts:
            if p["company"] == slug:
                p["company"] = entry["name"]
    return 200, posts


def cmd_poll(args) -> int:
    ws = workspace(args.workspace)
    cfg = load_cfg(ws, args.prefs)
    st = _state(ws)
    now = dt.datetime.now(UTC)
    companies = read_json(st / "companies.json", {})
    if not companies and not args.no_sync:
        print("No watch list yet: running sync first.")
        cmd_sync(args)
        companies = read_json(st / "companies.json", {})
    crowd = read_json(st / "crowd.json", {"keys": [], "titles": []})
    crowd_keys, crowd_titles = set(crowd.get("keys") or []), set(crowd.get("titles") or [])
    seen = read_json(st / "seen.json", {})
    baseline = not seen
    applied_pairs, applied_cos = load_applied(args.applied)

    targets = [c for c in companies.values() if not c.get("dead")]
    if args.max_companies:
        targets = targets[: args.max_companies]
    posts: list[dict] = []
    errors = 0
    started = time.time()
    with cf.ThreadPoolExecutor(max_workers=int(cfg.get("workers") or 8)) as pool:
        futs = {pool.submit(poll_company, c): c for c in targets}
        for fut in cf.as_completed(futs):
            c = futs[fut]
            try:
                status, got = fut.result()
            except Exception:
                status, got = 0, []
            if status == 200:
                c["fails"], c["last_ok"] = 0, now.date().isoformat()
                posts += got
            else:
                errors += 1
                if status == 404:
                    c["fails"] = int(c.get("fails") or 0) + 1
                    c["dead"] = c["fails"] >= 3
    if "kadoa" in cfg["sources"]:
        status, data = fetch_json(KADOA_URL, timeout=120)
        if isinstance(data, list):
            posts += norm_kadoa(data)
        else:
            print(f"kadoa: could not read the feed (HTTP {status})")
    if "getro" in cfg["sources"]:
        for board in cfg["getro_boards"]:
            for q in cfg["getro_queries"]:
                status, body = fetch(f"https://{board}/jobs?q={urllib.parse.quote(q)}")
                posts += norm_getro(board, body)
                time.sleep(1.0)

    drops: dict[str, int] = {}
    matched: dict[str, dict] = {}
    for p in posts:
        if not p["key"] or p["key"] in matched:
            continue
        ok, why = evaluate(p, cfg, now)
        if not ok:
            drops[why.split(":")[0]] = drops.get(why.split(":")[0], 0) + 1
            continue
        nco, nti = norm_company(p["company"]), norm_title(p["title"])
        if (nco, nti) in applied_pairs:
            drops["already in tracker"] = drops.get("already in tracker", 0) + 1
            continue
        p["applied_company"] = nco in applied_cos
        p["crowded"] = p["key"] in crowd_keys or f"{nco}|{nti}" in crowd_titles
        p["track"] = classify_track(p["title"])
        p["loc_tier"] = location_tier(p["locations"], p["remote"])[0]
        p["age_days"] = age_days(p["published"], now)
        p["score"], p["flags"] = score_post(p, now)
        matched[p["key"]] = p

    new = []
    stamp = now.isoformat(timespec="seconds")
    for key, p in matched.items():
        rec = seen.get(key)
        if rec is None:
            seen[key] = {"first_seen": stamp, "last_seen": stamp, "status": "new", "company": p["company"],
                         "title": p["title"], "url": p["url"], "score": p["score"], "track": p["track"],
                         "locations": p["locations"], "published": p["published"], "flags": p["flags"],
                         "crowded": p["crowded"], "source": p["source"]}
            new.append(p)
        else:
            rec.update({"last_seen": stamp, "score": p["score"], "flags": p["flags"], "crowded": p["crowded"]})
    write_json(st / "seen.json", seen)
    write_json(st / "companies.json", companies)

    new.sort(key=lambda p: (-p["score"], p.get("age_days") or 99))
    run_id = now.strftime("%Y%m%d-%H%M")
    write_json(st / f"new-{run_id}.json", new)
    report = render_report(new, cfg, run_id, len(targets), errors, len(posts), drops, baseline,
                           time.time() - started)
    (st / f"new-{run_id}.md").write_text(report)
    (st / "latest.md").write_text(report)
    print(report if not args.quiet else report.split("\n\n")[0])
    if args.notify and new:
        notify = Path(__file__).resolve().parents[2] / "job-run" / "scripts" / "notify.py"
        top = ", ".join(f"{p['company']} {p['title']}"[:60] for p in new[:3])
        subprocess.run([sys.executable, str(notify), "--title", f"job-watch: {len(new)} new internships",
                        "--message", top], check=False)
    return 0


def best_locations(locations: list[str]) -> list[str]:
    """Locations ordered by the user's ranking, so NYC shows first when a role lists it."""
    def rank(loc):
        tier, score = location_tier([loc])
        return -score if tier else 1
    return sorted([str(x) for x in locations or []], key=rank)


def _fmt_age(a) -> str:
    if a is None:
        return "?"
    return "today" if a < 1 else f"{int(a)}d"


def render_report(new: list[dict], cfg: dict, run_id: str, n_companies: int, errors: int, n_posts: int,
                  drops: dict, baseline: bool, secs: float) -> str:
    top = int(cfg.get("top") or 25)
    lines = [f"# job-watch {run_id}",
             "",
             f"New matches: {len(new)}. Checked {n_companies} company boards ({errors} failed) and "
             f"{', '.join(s for s in cfg['sources'] if s in ('kadoa', 'getro')) or 'no'} feeds: "
             f"{n_posts} postings in {secs:.0f}s. Tracks {', '.join(cfg['tracks'])}; terms {', '.join(cfg['terms'])}; "
             f"posted within {cfg['max_age_days']} days."]
    if baseline:
        lines.append("First poll: everything that matches counts as new. Later polls show only new postings.")
    if drops:
        lines.append("Filtered out: " + ", ".join(f"{k} {v}" for k, v in sorted(drops.items(), key=lambda kv: -kv[1])))
    lines += ["", "| # | Score | Company | Role | Track | Location | Posted | Flags | Link |",
              "|---|---|---|---|---|---|---|---|---|"]
    for i, p in enumerate(new[:top], 1):
        loc = "; ".join(best_locations(p["locations"])[:2]) or ("Remote" if p["remote"] else "?")
        lines.append(f"| {i} | {p['score']} | {p['company']} | {p['title']} | {p['track']} | {loc} | "
                     f"{_fmt_age(p.get('age_days'))} | {', '.join(p['flags'])} | {p['url']} |")
    if len(new) > top:
        lines.append(f"\n{len(new) - top} more in the JSON file for this run.")
    return "\n".join(lines) + "\n"


def cmd_show(args) -> int:
    ws = workspace(args.workspace)
    seen = read_json(_state(ws) / "seen.json", {})
    now = dt.datetime.now(UTC)
    rows = []
    for key, r in seen.items():
        if r.get("status") != "new":
            continue
        fs = age_days(r.get("first_seen"), now)
        if fs is not None and fs > args.days:
            continue
        rows.append((r.get("score", 0), key, r))
    rows.sort(key=lambda x: -x[0])
    if not rows:
        print("No unhandled matches. Run poll to check for new postings.")
        return 0
    for score, key, r in rows[: args.top]:
        loc = "; ".join(best_locations(r.get("locations") or [])[:2]) or "?"
        print(f"{score:>3}  {r['company']} | {r['title']} | {r.get('track')} | {loc} | "
              f"{', '.join(r.get('flags') or [])}\n     {r['url']}\n     key: {key}")
    return 0


def cmd_mark(args) -> int:
    ws = workspace(args.workspace)
    path = _state(ws) / "seen.json"
    seen = read_json(path, {})
    hits = [k for k in seen if k == args.key or seen[k].get("url") == args.key]
    if not hits:
        print(f"Not found: {args.key}")
        return 1
    for k in hits:
        seen[k]["status"] = args.status
    write_json(path, seen)
    print(f"Marked {len(hits)} as {args.status}")
    return 0


def cmd_add(args) -> int:
    ws = workspace(args.workspace)
    st = _state(ws)
    companies = read_json(st / "companies.json", {})
    parsed = parse_ats(args.url)
    if not parsed:
        print("Not a Greenhouse, Lever, Ashby or SmartRecruiters URL.")
        return 1
    added = add_company(companies, args.url, "manual", args.name or "")
    write_json(st / "companies.json", companies)
    print(("Added " if added else "Already watching ") + company_key(parsed[0], parsed[1]))
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--workspace")
    ap.add_argument("--prefs", help="preferences.yaml (default: <workspace>/profile/preferences.yaml)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("sync", help="build the watch list and the crowded set")
    s.add_argument("--applied", help="tracker rows JSON; its job URLs join the watch list")
    p = sub.add_parser("poll", help="check every watched company and feed")
    p.add_argument("--applied", help="tracker rows JSON, to skip roles already applied to")
    p.add_argument("--max-companies", type=int, default=0)
    p.add_argument("--no-sync", action="store_true")
    p.add_argument("--notify", action="store_true")
    p.add_argument("--quiet", action="store_true")
    sh = sub.add_parser("show", help="unhandled matches, best first")
    sh.add_argument("--days", type=float, default=14)
    sh.add_argument("--top", type=int, default=25)
    m = sub.add_parser("mark", help="set a match's status")
    m.add_argument("--key", required=True, help="job key or URL")
    m.add_argument("--status", required=True, choices=["new", "opened", "skipped", "applied"])
    a = sub.add_parser("add", help="watch one company from any of its job URLs")
    a.add_argument("--url", required=True)
    a.add_argument("--name")
    args = ap.parse_args(argv)
    return {"sync": cmd_sync, "poll": cmd_poll, "show": cmd_show, "mark": cmd_mark, "add": cmd_add}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
