"""Domain candidate generation, availability checking, and search volume lookup.

Availability strategy (free, no API key):
  1. DNS-over-HTTPS NS lookup (Google DoH) — if the domain resolves with NS
     records it is registered; skip the slower RDAP call.
  2. RDAP (rdap.org bootstrap, the modern WHOIS protocol) — HTTP 404 means the
     domain is unregistered, 200 means registered.

Search volume comes from the Keywords Everywhere API (1 credit per keyword).
"""

import json
import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Callable, List, Optional

import requests

DOH_URL = "https://dns.google/resolve"
# IANA bootstrap maps each TLD to its registry's RDAP base URL, letting us hit
# the registry directly instead of bouncing through rdap.org redirects.
RDAP_BOOTSTRAP_URL = "https://data.iana.org/rdap/dns.json"
RDAP_FALLBACK_BASE = "https://rdap.org/"

_rdap_bases: dict = {}
_rdap_lock = threading.Lock()
KE_DATA_URL = "https://api.keywordseverywhere.com/v1/get_keyword_data"

# Keywords Everywhere supports a limited country list; anything else = global
KE_COUNTRIES = {"us": "us", "gb": "uk", "uk": "uk", "au": "au", "ca": "ca",
                "in": "in", "nz": "nz", "za": "za"}

_collapse_re = re.compile(r"[^a-z0-9]+")

# Informational-intent filter: keywords a bottom-of-funnel domain shouldn't target.
# Leading question words catch "what is lvp flooring", "can you paint laminate", etc.
INFO_LEAD_WORDS = {
    "what", "whats", "why", "how", "when", "where", "who", "whose", "which",
    "can", "could", "should", "would", "will", "do", "does", "did",
    "is", "are", "was", "were", "am",
}
# Phrases anywhere in the keyword that signal informational/DIY intent.
INFO_PHRASES = (
    "how to", "what is", "step by step", "diy", "tutorial", "meaning",
    "definition", "guide", "tips", "ideas", "examples", "pros and cons",
    "reddit", "wiki", "youtube", "forum",
)


# Words allowed to repeat within a keyword ("flooring in stock in las vegas")
DUP_CHECK_STOPWORDS = {"to", "in", "for", "the", "a", "an", "and", "of", "on",
                       "by", "with", "near", "from"}


def is_suggest_artifact(keyword: str) -> bool:
    """Google Suggest sometimes fuses the query with a suggestion during char
    expansion ('flooring l' -> 'flooring laminate flooring'). The tell is a
    repeated non-stopword token — except idioms like 'wall to wall carpet',
    where the repeat sits exactly one stopword apart."""
    tokens = keyword.lower().split()
    seen: dict = {}
    for i, t in enumerate(tokens):
        if t in DUP_CHECK_STOPWORDS:
            continue
        if t in seen:
            prev = seen[t]
            idiom = (i - prev == 2) and tokens[i - 1] in DUP_CHECK_STOPWORDS
            if not idiom:
                return True
        seen[t] = i
    return False


# --- Local-intent detection ---------------------------------------------------
# City gazetteer: data/us_cities.txt (GeoNames cities with population >= 15k).
# Regenerate from https://download.geonames.org/export/dump/cities15000.zip

LOCAL_PHRASES = ("near me", "nearby", "near you", "in my area", "close to me", "open now")

US_STATES = {
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana", "maine",
    "maryland", "massachusetts", "michigan", "minnesota", "mississippi",
    "missouri", "montana", "nebraska", "nevada", "new hampshire", "new jersey",
    "new mexico", "new york", "north carolina", "north dakota", "ohio",
    "oklahoma", "oregon", "pennsylvania", "rhode island", "south carolina",
    "south dakota", "tennessee", "texas", "utah", "vermont", "virginia",
    "washington", "west virginia", "wisconsin", "wyoming",
}

# Two-letter state codes that are safe as standalone tokens. Deliberately
# excludes ones that collide with common words: IN, OR, ME, OK, HI, DE, OH...
SAFE_STATE_ABBREVS = {"az", "ca", "ct", "dc", "fl", "ga", "il", "ky", "nc",
                      "nj", "nm", "nv", "ny", "pa", "sc", "tn", "tx", "ut", "wi", "wv"}

# Metro nicknames and non-US places relevant to current projects — extend freely.
EXTRA_PLACES = {"nyc", "socal", "norcal", "vegas", "philly", "dfw", "atl", "oc",
                "bay area", "long island", "orange county", "makkah", "mecca",
                "madinah", "medina", "jeddah", "riyadh"}

# Gazetteer city names that are also ordinary words — too many false positives.
CITY_STOPLIST = {"normal", "surprise", "independence", "enterprise", "liberty",
                 "mobile", "price", "florence", "aurora", "eureka", "mission",
                 "orange"}

_places: set = set()
_places_lock = threading.Lock()


def _get_places() -> set:
    with _places_lock:
        if not _places:
            path = os.path.join(os.path.dirname(__file__), "data", "us_cities.txt")
            try:
                with open(path, encoding="utf-8") as f:
                    _places.update(line.strip() for line in f if line.strip())
            except FileNotFoundError:
                pass
            _places.difference_update(CITY_STOPLIST)
            _places.update(US_STATES, SAFE_STATE_ABBREVS, EXTRA_PLACES)
    return _places


def is_local(keyword: str) -> bool:
    """True if the keyword contains a geographic signal: a US city or state,
    a metro nickname, or a 'near me'-style phrase."""
    kw = keyword.lower().strip()
    padded = f" {kw} "
    if any(f" {p} " in padded for p in LOCAL_PHRASES):
        return True
    places = _get_places()
    tokens = kw.split()
    # Check every 1–3 word span against the gazetteer ("salt lake city")
    for n in (1, 2, 3):
        for i in range(len(tokens) - n + 1):
            if " ".join(tokens[i:i + n]) in places:
                return True
    return False


def is_informational(keyword: str) -> bool:
    kw = keyword.lower().strip()
    tokens = kw.split()
    if not tokens:
        return False
    if tokens[0] in INFO_LEAD_WORDS or kw.endswith("?"):
        return True
    padded = f" {kw} "
    return any(f" {p} " in padded for p in INFO_PHRASES)


def collapse(text: str) -> str:
    """'best laminate flooring' -> 'bestlaminateflooring'"""
    return _collapse_re.sub("", text.lower())


def classify_match(collapsed_kw: str, seed_cols: set) -> str:
    """Match type of the candidate domain relative to the seed keywords.

    exact   — domain is exactly a seed keyword (true EMD)
    partial — domain contains a seed keyword plus modifiers (PMD)
    related — suggest-discovered keyword that doesn't contain any seed
    """
    if collapsed_kw in seed_cols:
        return "exact"
    if any(s in collapsed_kw for s in seed_cols):
        return "partial"
    return "related"


def generate_candidates(keywords: List[str], seeds: List[str], tlds: List[str]) -> List[dict]:
    seed_cols = {collapse(s) for s in seeds if collapse(s)}
    seen: set = set()
    out: List[dict] = []
    for kw in keywords:
        name = collapse(kw)
        # DNS labels max 63 chars; skip degenerate/duplicate collapses
        if not (3 <= len(name) <= 63) or name in seen:
            continue
        seen.add(name)
        match = classify_match(name, seed_cols)
        for tld in tlds:
            out.append({"domain": f"{name}.{tld}", "keyword": kw, "tld": tld, "match": match})
    return out


def _rdap_base_for(tld: str) -> str:
    with _rdap_lock:
        if not _rdap_bases:
            try:
                data = requests.get(RDAP_BOOTSTRAP_URL, timeout=20).json()
                for tlds, urls in data.get("services", []):
                    for t in tlds:
                        _rdap_bases[t.lower()] = urls[0]
            except Exception:
                _rdap_bases["_failed"] = RDAP_FALLBACK_BASE
    return _rdap_bases.get(tld.lower(), RDAP_FALLBACK_BASE)


def check_domain(domain: str) -> str:
    """Returns 'available', 'taken', or 'unknown'."""
    try:
        r = requests.get(DOH_URL, params={"name": domain, "type": "NS"}, timeout=10)
        data = r.json()
        if data.get("Status") == 0 and data.get("Answer"):
            return "taken"
    except Exception:
        pass

    base = _rdap_base_for(domain.rsplit(".", 1)[-1])
    url = f"{base.rstrip('/')}/domain/{domain}"
    for attempt in range(4):
        try:
            r = requests.get(url, timeout=15)
            if r.status_code == 404:
                return "available"
            if r.status_code == 200:
                return "taken"
            if r.status_code == 429:
                retry_after = r.headers.get("Retry-After")
                time.sleep(float(retry_after) if retry_after else 2 * (attempt + 1))
                continue
            return "unknown"
        except Exception:
            time.sleep(1)
    return "unknown"


def check_domains(
    candidates: List[dict],
    progress_callback: Optional[Callable[[dict], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
    workers: int = 8,
) -> None:
    """Annotate each candidate dict in place with an 'available' field."""
    done = 0
    available = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(check_domain, c["domain"]): c for c in candidates}
        for fut in as_completed(futures):
            c = futures[fut]
            if should_cancel and should_cancel():
                for f in futures:
                    f.cancel()
                break
            c["available"] = fut.result()
            done += 1
            if c["available"] == "available":
                available += 1
            if progress_callback and (done % 5 == 0 or done == len(candidates) or c["available"] == "available"):
                progress_callback({
                    "type": "progress",
                    "stage": "availability",
                    "done": done,
                    "total": len(candidates),
                    "available": available,
                    "message": f"Checked {done}/{len(candidates)} domains — {available} available",
                })
    for c in candidates:
        c.setdefault("available", "unknown")


# MSV disk cache: never pay Keywords Everywhere twice for the same keyword.
# Entries expire after 30 days (search volumes drift slowly).
MSV_CACHE = os.path.join(os.path.dirname(__file__), ".msv_cache.json")
MSV_CACHE_TTL = 30 * 86400
_msv_lock = threading.Lock()


def _load_msv_cache() -> dict:
    try:
        with open(MSV_CACHE) as f:
            return json.load(f)
    except Exception:
        return {}


def _save_msv_cache(cache: dict) -> None:
    try:
        with open(MSV_CACHE, "w") as f:
            json.dump(cache, f)
    except OSError:
        pass


# Last-known KE credit balance, persisted across restarts. KE has no free
# balance endpoint — the balance only rides along in paid volume responses.
KE_CREDITS_CACHE = os.path.join(os.path.dirname(__file__), ".ke_credits.json")


def _save_ke_credits(credits) -> None:
    try:
        with open(KE_CREDITS_CACHE, "w") as f:
            json.dump({"credits": credits, "ts": time.time()}, f)
    except OSError:
        pass


def load_ke_credits() -> Optional[dict]:
    try:
        with open(KE_CREDITS_CACHE) as f:
            return json.load(f)
    except Exception:
        return None


def probe_ke_credits(api_key: str):
    """Fetch the current balance by spending 1 credit on a throwaway keyword."""
    _, credits = fetch_volumes(["seo"], "us", api_key)
    return credits


def fetch_volumes(
    keywords: List[str],
    gl: str,
    api_key: str,
    progress_callback: Optional[Callable[[dict], None]] = None,
    should_cancel: Optional[Callable[[], bool]] = None,
) -> tuple:
    """(keyword -> {vol, cpc, competition}, credits remaining) via Keywords
    Everywhere (100 kw/request). There is no standalone credits endpoint;
    the balance rides along in every response envelope."""
    country = KE_COUNTRIES.get(gl.lower(), "")
    vols: dict = {}
    credits = None

    # Serve from the disk cache first; only pay for keywords we don't know.
    with _msv_lock:
        cache = _load_msv_cache()
    now = time.time()
    to_fetch: List[str] = []
    for kw in keywords:
        entry = cache.get(f"{country}|{kw}")
        if entry and now - entry.get("ts", 0) < MSV_CACHE_TTL:
            vols[kw] = entry["data"]
        else:
            to_fetch.append(kw)
    if vols and progress_callback:
        progress_callback({
            "type": "status", "stage": "volume",
            "message": f"MSV: {len(vols)} keywords from cache, fetching {len(to_fetch)} ({len(to_fetch)} credits)…",
        })

    for i in range(0, len(to_fetch), 100):
        if should_cancel and should_cancel():
            break
        batch = to_fetch[i:i + 100]
        r = requests.post(
            KE_DATA_URL,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            data={"country": country, "currency": "usd", "dataSource": "gkp", "kw[]": batch},
            timeout=60,
        )
        r.raise_for_status()
        payload = r.json()
        credits = payload.get("credits", credits)
        for item in payload.get("data", []):
            kw = item.get("keyword", "")
            data = {
                "vol": item.get("vol"),
                "cpc": (item.get("cpc") or {}).get("value"),
                "competition": item.get("competition"),
            }
            vols[kw] = data
            cache[f"{country}|{kw}"] = {"ts": now, "data": data}
        if progress_callback:
            done = min(i + 100, len(to_fetch))
            progress_callback({
                "type": "progress",
                "stage": "volume",
                "done": done,
                "total": len(to_fetch),
                "message": f"MSV: fetched {done}/{len(to_fetch)} keywords…",
            })
    if to_fetch:
        with _msv_lock:
            _save_msv_cache(cache)
    if credits is not None:
        _save_ke_credits(credits)
    return vols, credits
