# version: 2026-12-13 | 36889913
"""
tcg_scraper.py
 
Scrapes TCGPlayer's internal JSON APIs (the same ones tcgplayer.com's own
React frontend calls) to look up a Pokemon card, its current lowest
price+shipping per condition, and recent sales per condition.
 
IMPORTANT: These are unofficial, reverse-engineered endpoints. TCGPlayer
does not publish a public API for this data (their official Catalog/Pricing
API requires a partner key and doesn't include shipping-inclusive lowest
listings or sales history the way this does). That means:
  - Endpoints/payload shapes can change without notice.
  - Heavy/frequent use may get your IP rate-limited or blocked.
  - This is intended for light personal use, not high-volume querying.
 
If something breaks, the fastest way to fix it is:
  1. Open tcgplayer.com in a browser, go to a card's page, open DevTools
     Network tab, and search for the term.
  2. Look for XHR requests to mp-search-api.tcgplayer.com or
     mpapi.tcgplayer.com and diff the request/response shape against
     what's below.
"""
 
import json
import logging
import os
import re
import requests
import threading
import time
import unicodedata
from urllib.parse import urlencode, quote_plus
from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
from datetime import date, datetime, timezone
 
log = logging.getLogger(__name__)
 
SEARCH_URL = "https://mp-search-api.tcgplayer.com/v1/search/request"
LISTINGS_URL = "https://mp-search-api.tcgplayer.com/v1/product/{product_id}/listings"
LATEST_SALES_URL = "https://mpapi.tcgplayer.com/v2/product/{product_id}/latestsales"
PRODUCT_PAGE_URL = "https://www.tcgplayer.com/product/{product_id}"
def condition_url(product_id, condition, printing_filter=None):
    """Product page pre-filtered to one condition and, if given, the printing(s):
    ...?Printing=Unlimited+Holofoil&Condition=Lightly+Played"""
    params = []
    names = _printing_names(printing_filter)
    if names:
        params.append(("Printing", "|".join(names)))
    params.append(("Condition", condition))
    return (PRODUCT_PAGE_URL.format(product_id=product_id) + "?"
            + urlencode(params, quote_via=quote_plus))
 
 
def product_url(product_id, printing_filter=None):
    """Product page, filtered to the selected printing(s) when there is one."""
    base = PRODUCT_PAGE_URL.format(product_id=product_id)
    names = _printing_names(printing_filter)
    if not names:
        return base
    return base + "?" + urlencode({"Printing": "|".join(names)}, quote_via=quote_plus)
 
 
SET_NAMES_URL = "https://mpapi.tcgplayer.com/v2/Catalog/SetNames"
 
HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    ),
    "Content-Type": "application/json",
    "Origin": "https://www.tcgplayer.com",
    "Referer": "https://www.tcgplayer.com/",
    "Accept": "application/json",
}
 
# Standard TCGPlayer condition tiers for singles, ordered best to worst.
CONDITION_ORDER = [
    "Near Mint",
    "Lightly Played",
    "Moderately Played",
    "Heavily Played",
    "Damaged",
]
 
 
class TCGScraperError(Exception):
    pass
 
 
def _optional_number(value):
    """
    Like _unwrap_number, but returns None when there's no usable value
    (missing, null, non-numeric, or <= 0) instead of 0.0. Used for fields
    where "no data" must stay distinguishable from a real number, e.g. a
    card with no market price should sort last rather than as $0.
    """
    if value is None or value == "":
        return None
    n = _unwrap_number(value)
    return n if n > 0 else None
 
 
def _unwrap_number(value):
    """
    TCGPlayer's listings API inconsistently represents numbers: sometimes
    as a plain number (54.99), sometimes as an object like
    {"source": "60.0", "parsedValue": 60} (seen on round-number listings).
    This normalizes either form to a plain float.
    """
    if isinstance(value, dict):
        return float(value.get("parsedValue", 0) or 0)
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0
 
 
# Sellers sometimes list a non-English printing (Japanese/Korean/Chinese)
# under the English language filter, mentioning the real language only in
# a free-text listing comment/caption (e.g. "Japanese Suicune"). Word
# boundaries (\b) keep short codes like "jp"/"kr"/"cn" from matching inside
# unrelated words, though they can still false-positive on a seller name or
# unrelated note that happens to contain one of these tokens — tune the
# list below if that turns out to be a problem in practice.
FOREIGN_LANGUAGE_PATTERN = re.compile(
    r"\b(japanese|japan|jpn|jap|jp|korean|korea|kor|kr|chinese|china|chn|cn|prc|spanish|spain|italian|german|germany|deutsch)\b",
    re.IGNORECASE,
)
 
# --- Language (English / Japanese) -------------------------------------------
#
# The UI's language toggle picks which TCGPlayer product line is searched and
# which language eBay results are limited to.
#   product_line     TCGPlayer's productLineName filter value (URL-style name)
#   listing_language TCGPlayer's per-listing "language" filter value
#   set_category_id  TCGPlayer categoryId used to fetch set release dates
#                    (Pokemon = 3; Pokemon Japan = 85 -- unverified, see README;
#                    if wrong, "Set order" sorting falls back to setId)
#   ebay_language    eBay's "Language" item-specific value
LANGUAGE_CHOICES = [("en", "English"), ("jp", "Japanese")]
LANGUAGE_SETTINGS = {
    "en": {"product_line": "pokemon", "listing_language": "English",
           "set_category_id": 3, "ebay_language": "English"},
    "jp": {"product_line": "pokemon-japan", "listing_language": "Japanese",
           "set_category_id": 85, "ebay_language": "Japanese"},
}
DEFAULT_LANGUAGE = "en"
 
 
def resolve_language(value):
    """Anything unrecognised (or missing) means English."""
    return value if value in LANGUAGE_SETTINGS else DEFAULT_LANGUAGE
 
 
# Same idea as FOREIGN_LANGUAGE_PATTERN, but for Japanese searches: Japanese
# is now the wanted language, so it's left out and everything else is dropped.
FOREIGN_LANGUAGE_PATTERN_JP = re.compile(
    r"\b(korean|korea|kor|kr|chinese|china|chn|cn|prc|spanish|spain|italian|german|germany|deutsch)\b",
    re.IGNORECASE,
)
 
 
def foreign_language_pattern(language=DEFAULT_LANGUAGE):
    """The regex of languages to exclude when `language` is the wanted one."""
    if resolve_language(language) == "jp":
        return FOREIGN_LANGUAGE_PATTERN_JP
    return FOREIGN_LANGUAGE_PATTERN
 
 
# Confirmed from a real listings response: a seller's custom caption lives
# at listing["customData"]["title"] and/or listing["customData"]["description"]
# (that's how "Japanese Suicune" showed up for a mislabeled-as-English listing).
# Keeping a couple of generic fallback key names too, in case a different
# product/listing type surfaces free text somewhere else.
_CAPTION_KEY_HINTS = ("comment", "caption", "note")
 
 
def _listing_caption_text(listing):
    """Pull together any free-text fields on a listing that might reveal
    the actual (possibly mislabeled) language/edition, so we can check
    them for language mentions."""
    parts = []
 
    custom_data = listing.get("customData")
    if isinstance(custom_data, dict):
        for key in ("title", "description"):
            value = custom_data.get(key)
            if isinstance(value, str) and value:
                parts.append(value)
 
    # Fallback: any other top-level field whose key name looks caption-like.
    for key, value in listing.items():
        if isinstance(value, str) and any(hint in key.lower() for hint in _CAPTION_KEY_HINTS):
            parts.append(value)
 
    return " ".join(parts)
 
 
def _is_foreign_language_listing(listing, language=DEFAULT_LANGUAGE):
    text = _listing_caption_text(listing)
    if not text:
        return False
    return bool(foreign_language_pattern(language).search(text))
 
 
def _session():
    """
    Create a session and prime it with cookies from a normal page visit.
    TCGPlayer's search/listings/sales APIs appear to expect at least a
    session cookie (load-balancer affinity, visitor key, etc.) set by
    visiting the site itself — calling the JSON endpoints cold, with no
    cookies at all, is a plausible source of 400s.
    """
    s = requests.Session()
    s.headers.update(HEADERS)
    try:
        s.get("https://www.tcgplayer.com/", timeout=10)
    except requests.RequestException:
        pass  # if priming fails, fall through and try the API call anyway
    # Force the US market/currency regardless of what the priming request's
    # geo-IP lookup would otherwise default to (e.g. CA for a Canadian IP).
    s.cookies.set("setting", "CD=US&M=1", domain=".tcgplayer.com")
    # Optional: browse as a logged-in (dummy) account, which TCGPlayer may
    # show more sales/listings to. Set the TCG_AUTH_TICKET environment
    # variable to that account's "TCGAuthTicket_Production" cookie value
    # (see README). Never hardcode it in this file.
    auth_ticket = os.environ.get("TCG_AUTH_TICKET", "").strip()
    if auth_ticket:
        s.cookies.set("TCGAuthTicket_Production", auth_ticket, domain=".tcgplayer.com")
    return s
 
 
# A primed session costs a round trip to tcgplayer.com's homepage, so card-page
# lookups reuse one for a few minutes instead of priming two per page view.
# TCG_SESSION_TTL_SECONDS=0 turns this off (a fresh session every time).
SHARED_SESSION_TTL_SECONDS = int(os.environ.get("TCG_SESSION_TTL_SECONDS", "600"))
_shared = {"session": None, "ts": 0.0}
_shared_lock = threading.Lock()


def _shared_session():
    if SHARED_SESSION_TTL_SECONDS <= 0:
        return _session()
    with _shared_lock:
        if _shared["session"] is None or (time.time() - _shared["ts"]) > SHARED_SESSION_TTL_SECONDS:
            _shared["session"] = _session()
            _shared["ts"] = time.time()
        return _shared["session"]


def _reset_shared_session():
    """Forget the shared session (called after a failed lookup, so the next one starts clean)."""
    with _shared_lock:
        _shared["session"] = None


# TCGPlayer's gateway sometimes answers 429/502/503/504 (an HTML error page)
# or drops the connection. Those are usually gone a few seconds later, so
# retry them instead of failing the whole lookup (a 504 on listings page 4
# used to throw away pages 1-3 and the entire card).
RETRY_STATUSES = (429, 502, 503, 504)
POST_ATTEMPTS = 3
POST_BACKOFF_SECONDS = 2.0


def _post_with_retry(session, url, **kwargs):
    """session.post(), retried with a growing pause on transient failures.
    Returns the last response (even if still a 5xx) so callers keep their
    existing status handling; re-raises the last network error."""
    for attempt in range(POST_ATTEMPTS):
        last = attempt == POST_ATTEMPTS - 1
        try:
            resp = session.post(url, **kwargs)
        except requests.RequestException as e:
            if last:
                raise
            log.info("POST %s failed (%s); retrying", url, e)
        else:
            if resp.status_code not in RETRY_STATUSES or last:
                return resp
            log.info("POST %s returned %s; retrying", url, resp.status_code)
        time.sleep(POST_BACKOFF_SECONDS * (attempt + 1))


def build_query(name, set_name=None, card_number=None):
    """Combine the description fields into one search string."""
    parts = [name]
    if set_name:
        parts.append(set_name)
    if card_number:
        parts.append(str(card_number))
    return " ".join(p for p in parts if p)
 
 
SEARCH_PAGE_SIZE = 24   # what TCGPlayer's own search page requests
SEARCH_MAX_PAGES = 8          # name given: up to 72 candidates per query
SEARCH_MAX_PAGES_BROWSE = 10  # no name (e.g. a whole set): up to 240
 
 
def _search_once(session, query, language=DEFAULT_LANGUAGE, max_pages=SEARCH_MAX_PAGES,
                 printing=None):
    """Run one search query (paged) and return candidate dicts."""
    candidates, seen_ids = [], set()
    for page in range(max_pages):
        batch, more = _search_page(session, query, language, page, printing)
        for c in batch:
            if c["product_id"] not in seen_ids:
                seen_ids.add(c["product_id"])
                candidates.append(c)
        if not more:
            break
    return candidates


def _search_page(session, query, language, page, printing=None):
    """One page of search results. Returns (candidates, has_more_pages)."""
    lang = LANGUAGE_SETTINGS[resolve_language(language)]
    candidates, seen_ids = [], set()
    term = {"productLineName": [lang["product_line"]], "productTypeName": ["Cards"]}
    listing_term = {"sellerStatus": "Live", "channelId": 0, "language": [lang["listing_language"]]}
    if printing:
        # Confirmed from the website's request for ?Printing=Holofoil: the
        # filter goes in listingSearch.filters.term.printing, as a list.
        listing_term["printing"] = _printing_names(printing)
    payload = {
        "algorithm": "sales_exp_fields_experiment",
        "from": page * SEARCH_PAGE_SIZE,
        "size": SEARCH_PAGE_SIZE,
        "filters": {
            # Pokemon (or Pokemon Japan) *cards* only (no sealed product,
            # accessories, etc.)
            "term": term,
            "range": {},
            "match": {},
        },
        "listingSearch": {
            "context": {"cart": {"packages": {}}},
            "filters": {
                "term": listing_term,
                "range": {"quantity": {"gte": 1}},
                "exclude": {"channelExclusion": 0},
            },
        },
        "context": {"cart": {"packages": {}}, "shippingCountry": "US"},
        "settings": {"useFuzzySearch": True, "didYouMean": {}},
        "sort": {"field": "market-price", "order": "desc"},
    }
    params = {"q": query, "isList": "false", "mpfev": "5580"}
    resp = session.post(SEARCH_URL, params=params, json=payload, timeout=15)
    if resp.status_code != 200:
        raise TCGScraperError(
            f"Search request failed ({resp.status_code}). "
            f"TCGPlayer's search endpoint or payload shape may have changed. "
            f"Response body: {resp.text[:800]}"
        )
    data = resp.json()
    try:
        block = data["results"][0]
        results = block["results"]
    except (KeyError, IndexError, TypeError):
        raise TCGScraperError(
            "Unexpected search response shape from TCGPlayer — "
            "the API contract likely changed. Raw keys: " + str(list(data.keys()))
        )
 
    for r in results:
        # productId can arrive as an int, a float (480498.0), or a
        # {"parsedValue": ...} object; downstream URLs need a plain int.
        product_id = int(_unwrap_number(r.get("productId")))
        if not product_id or product_id in seen_ids:
            continue
        seen_ids.add(product_id)
        candidates.append({
            "product_id": product_id,
            "name": r.get("productName", ""),
            "set_name": r.get("setName", ""),
            "number": (r.get("customAttributes") or {}).get("number", ""),
            "rarity": r.get("rarityName", ""),
            # For the picker page's sort dropdown.
            "market_price": _optional_number(r.get("marketPrice")),
            "set_id": (lambda n: int(n) if n else None)(_optional_number(r.get("setId"))),
            "image_url": f"https://tcgplayer-cdn.tcgplayer.com/product/{product_id}_200w.jpg",
            "url": PRODUCT_PAGE_URL.format(product_id=product_id),
        })

    total = _unwrap_number(block.get("totalResults", 0))
    more = not (len(results) < SEARCH_PAGE_SIZE
                or (total and (page + 1) * SEARCH_PAGE_SIZE >= total))
    return candidates, more


def _norm_number(value):
    """'004/102' -> '4', '4' -> '4', 'TG05/TG30' -> 'tg05'."""
    n = str(value or "").split("/")[0].strip().lower()
    return str(int(n)) if n.isdigit() else n
 
 
def _name_tokens(text):
    """Lowercase, accent-free word set: 'Pokémon Farfetch\'d-GX' -> {'pokemon','farfetchd','gx'}."""
    text = unicodedata.normalize("NFKD", str(text or ""))
    text = "".join(ch for ch in text if not unicodedata.combining(ch)).lower()
    text = re.sub(r"['\u2019`]", "", text)          # farfetch'd -> farfetchd
    return set(re.sub(r"[^a-z0-9]+", " ", text).split())
 
def _is_code_card(c):
    haystack = f"{c.get('name','')} {c.get('set_name','')} {c.get('rarity','')}".lower()
    return "code card" in haystack

def _name_matches(product_name, wanted_name):
    """True if every word of the searched card name appears in the product's name."""
    want = _name_tokens(wanted_name)
    return bool(want) and want <= _name_tokens(product_name)


def _filter_candidates(candidates, set_name, card_number, name=None):
    """
    Narrow results locally by card number and set name. Matching happens
    here rather than in the search text because number formats vary
    ("004/102" vs "4/102"). If a filter would remove everything (e.g. the
    field isn't reported in that format), it's skipped rather than emptying
    the list.
    """
    out = [c for c in candidates if not _is_code_card(c)]
    if name:
        # Strict on purpose (no fallback): TCGPlayer's fuzzy search matches the
        # text against every field, so keep only cards whose NAME matches.
        out = [c for c in out if _name_matches(c["name"], name)]
    if card_number:
        want = _norm_number(card_number)
        narrowed = [c for c in out if _norm_number(c["number"]) == want]
        if narrowed:
            out = narrowed
    if set_name:
        want = set_name.strip().lower()
        narrowed = [
            c for c in out
            if c["set_name"] and (want in c["set_name"].lower() or c["set_name"].lower() in want)
        ]
        if narrowed:
            out = narrowed
    return out
 
 
# --- Set release dates (for "Set order" sorting) ---------------------------
#
# The search response only gives a numeric setId, which isn't chronological.
# TCGPlayer's SetNames catalog lists every Pokemon set with a releaseDate, so
# we look dates up there. The set list only changes about monthly, so it's
# cached in memory instead of being fetched on every search.
 
SET_CACHE_TTL_SECONDS = 24 * 60 * 60        # refresh the set list daily
SET_RETRY_AFTER_FAILURE_SECONDS = 5 * 60    # don't hammer TCGPlayer if it's failing
# Which field in a SetNames row equals the search result's setId isn't
# something I could confirm without a real response, so we try these and keep
# whichever one actually overlaps the setIds in the current search results.
_SET_ID_KEYS = ("setNameId", "setId", "id")
 
_set_caches = {}  # language -> {"rows", "fetched_at", "last_attempt"}
 
 
def _parse_release_date(value):
    """Best-effort conversion of a releaseDate value to a datetime.date."""
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        ts = float(value)
        ts = ts / 1000.0 if ts > 1e11 else ts  # milliseconds -> seconds
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc).date()
        except (OverflowError, OSError, ValueError):
            return None
    text = str(value).strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", text)  # 2001-09-21 / 2001-09-21T00:00:00Z
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    for fmt in ("%m/%d/%Y", "%B %d, %Y", "%b %d, %Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            pass
    return None
 
 
def _find_set_rows(obj, depth=0):
    """Locate the list of set dicts (the ones with a releaseDate) anywhere in
    the response, whatever it's wrapped in ({"results": [...]}, a bare list...)."""
    if depth > 4:
        return None
    if isinstance(obj, list):
        if any(isinstance(x, dict) and "releaseDate" in x for x in obj[:10]):
            return obj
        for x in obj:
            found = _find_set_rows(x, depth + 1)
            if found:
                return found
    elif isinstance(obj, dict):
        for v in obj.values():
            if isinstance(v, (list, dict)):
                found = _find_set_rows(v, depth + 1)
                if found:
                    return found
    return None
 
 
def _load_sets(language=DEFAULT_LANGUAGE):
    """Cached [{"ids": {key: int}, "date": date|None}, ...] from SetNames.
    On failure, keeps serving the last good (possibly stale) list; returns []
    if there's never been one. Never raises — sorting is a nicety and must
    not break a search. Cached separately per language (English and Japanese
    sets live in different TCGPlayer categories)."""
    language = resolve_language(language)
    _set_cache = _set_caches.setdefault(
        language, {"rows": None, "fetched_at": 0.0, "last_attempt": 0.0})
    now = time.time()
    rows = _set_cache["rows"]
    if rows is not None and (now - _set_cache["fetched_at"]) < SET_CACHE_TTL_SECONDS:
        return rows
    if rows is None and (now - _set_cache["last_attempt"]) < SET_RETRY_AFTER_FAILURE_SECONDS \
            and _set_cache["last_attempt"]:
        return []
    _set_cache["last_attempt"] = now
    try:
        headers = {k: v for k, v in HEADERS.items() if k != "Content-Type"}
        resp = requests.get(SET_NAMES_URL, params={"categoryId": LANGUAGE_SETTINGS[language]["set_category_id"],
                                    "mpfev": 5616},
                            headers=headers, timeout=10)
        resp.raise_for_status()
        raw = _find_set_rows(resp.json())
        if not raw:
            raise ValueError("no set list with releaseDate found in response")
        parsed = []
        for item in raw:
            if not isinstance(item, dict):
                continue
            ids = {}
            for key in _SET_ID_KEYS:
                n = _optional_number(item.get(key))
                if n:
                    ids[key] = int(n)
            parsed.append({"ids": ids, "date": _parse_release_date(item.get("releaseDate"))})
        _set_cache.update(rows=parsed, fetched_at=now)
        return parsed
    except Exception as e:  # network, JSON, shape — all just mean "no dates this time"
        log.warning("Could not load set release dates (%s); %s", e,
                    "using stale list" if rows is not None else "set order will fall back to setId")
        return rows or []
 
 
def annotate_release_dates(candidates, language=DEFAULT_LANGUAGE):
    """Adds set_release (ISO date string) and set_release_ord (sortable int)
    to each candidate whose set is found; leaves them None otherwise."""
    for c in candidates:
        c["set_release"] = None
        c["set_release_ord"] = None
    wanted = {c["set_id"] for c in candidates if c.get("set_id")}
    if not wanted:
        return
    rows = _load_sets(language)
    if not rows:
        return
    best_key, best_hits = None, 0
    for key in _SET_ID_KEYS:
        have = {r["ids"][key] for r in rows if key in r["ids"]}
        if len(wanted & have) > best_hits:
            best_key, best_hits = key, len(wanted & have)
    if best_key is None:
        log.warning("No SetNames id field matched the search results' setIds %s; "
                    "sample row ids: %s", sorted(wanted)[:5], [r["ids"] for r in rows[:3]])
        return
    dates = {r["ids"][best_key]: r["date"] for r in rows if best_key in r["ids"] and r["date"]}
    for c in candidates:
        d = dates.get(c.get("set_id"))
        if d:
            c["set_release"] = d.isoformat()
            c["set_release_ord"] = d.toordinal()
 
 
# --- Hiding cards that don't have the chosen printing ------------------------
#
# TCGPlayer's search results don't say which printings a card has, so when a
# printing is chosen we ask each candidate's listings. That's one request per
# candidate (cached for hours, run a few at a time, with an overall time cap).
# If a card's printings can't be determined, it is KEPT rather than hidden.
 
PRINTING_CHECK_WORKERS = 6
PRINTING_CHECK_TIMEOUT_SECONDS = 20
 
 
def get_product_printings(product_id, session=None, candidate=None, language=DEFAULT_LANGUAGE,
                          printing_filter=None):
    """
    The printings a product currently has live listings for, e.g.
    {"Normal", "Reverse Holofoil"}. Cached. Raises TCGScraperError when it
    can't be determined reliably (the caller then keeps the card).
    """
    product_id = int(float(product_id))
    cached = _cached_printings(product_id)
    if cached is not None:
        return set(cached)
    payload = {
        "filters": {
            "term": {"sellerStatus": "Live", "channelId": 0},
            "range": {"quantity": {"gte": 1}},
            "exclude": {"channelExclusion": 0},
        },
        "from": 0,
        "size": LISTINGS_PAGE_SIZE,
        "sort": {"field": "price+shipping", "order": "asc"},
        "context": {"cart": {"packages": {}}, "shippingCountry": "US"},
    }
    s = session or _session()
    url = LISTINGS_URL.format(product_id=product_id)
    resp = _post_with_retry(s, url, json=payload, timeout=15)
    if resp.status_code != 200:
        raise TCGScraperError(f"Printings check failed ({resp.status_code}) for product {product_id}.")
    try:
        block = resp.json()["results"][0]
        rows = block.get("results") or []
    except (KeyError, IndexError, TypeError, ValueError):
        raise TCGScraperError(f"Unexpected listings response for product {product_id}.")
    facet = {a["value"] for a in (block.get("aggregations") or {}).get("printing", []) or [] if a.get("value")}
    seen = {r["printing"] for r in rows if r.get("printing")}
    if not facet and len(rows) >= LISTINGS_PAGE_SIZE:
        # No printing breakdown and a full page of results: a printing that only
        # appears beyond the cheapest listings can't be ruled out from this page.
        # Ask for the wanted printing directly instead.
        names = _printing_names(printing_filter)
        if not names:
            raise TCGScraperError(f"Can't rule out printings for product {product_id}.")
        payload["filters"]["term"]["printing"] = names
        resp = _post_with_retry(s, url, json=payload, timeout=15)
        if resp.status_code != 200:
            raise TCGScraperError(f"Printing check failed ({resp.status_code}) for product {product_id}.")
        try:
            matches = resp.json()["results"][0].get("results") or []
        except (KeyError, IndexError, TypeError, ValueError):
            raise TCGScraperError(f"Unexpected listings response for product {product_id}.")
        # Not cached: this answers for the wanted printing only, not the full list.
        return seen | {r["printing"] for r in matches if r.get("printing")}
    found = facet | seen
    if not found and candidate is not None:
        # No live listings: ask TCGPlayer's catalog instead.
        try:
            found = get_catalog_printings(candidate, language, s)
        except TCGScraperError as e:
            names = _printing_names(printing_filter)
            if not names:
                raise
            # The catalog can't tell us either, so trust the printing the user
            # chose. Not cached: it's an assumption, not something TCGPlayer said.
            log.info("No listings and no catalog answer for product %s (%s); "
                     "assuming the selected printing.", product_id, e)
            return {names[0]}
    _store_printings(product_id, found, allow_empty=True)
    return found
 
 
def filter_candidates_by_printing(candidates, printing_filter, session=None,
                                  language=DEFAULT_LANGUAGE):
    """
    Keep candidates that have `printing_filter` (an exact printing name).
    Returns (kept, hidden_count, unchecked_count); unchecked ones are kept.
    """
    if not printing_filter or not candidates:
        return list(candidates), 0, 0
    session = session or _session()  # one session (one cookie-priming request) for every check
 
    known = {}  # product_id -> set of printings; missing = couldn't be checked
    pending = []
    for c in candidates:
        cached = _cached_printings(c["product_id"])
        if cached is not None:
            known[c["product_id"]] = set(cached)
        else:
            pending.append(c["product_id"])
 
    if pending:
        pool = ThreadPoolExecutor(max_workers=PRINTING_CHECK_WORKERS)
        by_id = {c["product_id"]: c for c in candidates}
        futures = {pool.submit(get_product_printings, pid, session, by_id[pid], language,
                                printing_filter): pid
                   for pid in pending}
        try:
            for fut in as_completed(futures, timeout=PRINTING_CHECK_TIMEOUT_SECONDS):
                try:
                    known[futures[fut]] = fut.result()
                except Exception as e:
                    log.warning("Printing check for product %s failed: %s", futures[fut], e)
        except FuturesTimeout:
            log.warning("Printing checks timed out; keeping the cards not yet checked")
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
 
    kept, hidden, unchecked = [], 0, 0
    for c in candidates:
        printings = known.get(c["product_id"])
        if printings is None:
            kept.append(c)
            unchecked += 1
        elif any(_matches_printing(p, printing_filter) for p in printings):
            # A combined filter ("Holofoil|Unlimited Holofoil") is narrowed to the
            # printing(s) this product actually has, so links can carry that.
            have = {p.strip().lower() for p in printings}
            matched = [n for n in _printing_names(printing_filter) if n.lower() in have]
            c["matched_printing"] = "|".join(matched)
            kept.append(c)
        else:
            hidden += 1
    return kept, hidden, unchecked
 
 
def _has_number(candidates, card_number):
    want = _norm_number(card_number)
    return any(_norm_number(c["number"]) == want for c in candidates)
 
 
def find_candidates(name, set_name=None, card_number=None, printing_filter=None, report=None,
                    language=DEFAULT_LANGUAGE):
    """
    Search from most to least specific until something matches:
      1. name + set
      2. name only
    (a number-only search is used when there is no name or set)
    Results are always narrowed locally by set/number (see _filter_candidates);
    the number matches anything before the "/" ("115" finds "115/112").
    When a card number is given, a first (strict) pass only accepts queries
    whose results include that number, moving on to broader queries before a
    second pass falls back to accepting any results.
    If printing_filter is given (an exact TCGPlayer printing name such as
    "Reverse Holofoil"), cards without that printing are left out. TCGPlayer's
    search-level printing filter does NOT exclude products, so each candidate
    is checked individually (see filter_candidates_by_printing). If `report`
    is a dict, it's filled in with {"hidden": n} so a caller can explain an
    empty result. Returns (candidates, note); note explains broader searches
    and hidden cards.
    """
    s = _session()
    # The card number is NOT part of the search text: TCGPlayer's text search
    # doesn't match "115" against a card numbered "115/112", so it returned
    # nothing and forced a fallback. The number is matched locally instead
    # (see _filter_candidates / _norm_number: everything before the "/").
    queries = []
    for q in (
        build_query(name, set_name),
        build_query(name),
    ):
        if q and q not in queries:
            queries.append(q)
    if not queries and card_number:
        queries.append(build_query("", None, card_number))  # number only: nothing else to search by
 
    # With a number, the wanted card may be far down a long name-only result
    # list (sorted by price), so read more pages before filtering locally.
    pages = SEARCH_MAX_PAGES if (name and not card_number) else SEARCH_MAX_PAGES_BROWSE
    label = printing_label(printing_filter)
    cache = {}
 
    def search(q):
        if q not in cache:
            cache[q] = _filter_candidates(
                _search_once(s, q, language, max_pages=pages), set_name, card_number, name)
        return cache[q]
 
    for strict in ((True, False) if card_number else (False,)):
        emptied_by_printing = False  # earlier query found cards, but none had the printing
        for i, q in enumerate(queries):
            found = search(q)
            if not found:
                continue
            if strict and not _has_number(found, card_number):
                continue  # number not in these results; try a broader query
            notes = []
            if card_number and not _has_number(found, card_number):
                notes.append(f'No card numbered "{card_number}" was found, so these are all the '
                             f'results for "{q}".')
            if printing_filter:
                found, hidden, unchecked = filter_candidates_by_printing(
                    found, printing_filter, session=s, language=language)
                if report is not None:
                    report["hidden"] = max(report.get("hidden", 0), hidden)
                if not found:
                    emptied_by_printing = True
                    continue
            else:
                hidden = unchecked = 0
            if i and emptied_by_printing:
                notes.append(f'None of the cards for "{queries[0]}" have a {label} printing, '
                             f'so these are results for "{q}".')
            elif i:
                notes.append(f'No results for "{queries[0]}", so these are results for "{q}".')
            if printing_filter:
                if hidden:
                    notes.append(f"Showing only cards with a {label} printing ({hidden} hidden).")
                if unchecked:
                    notes.append(f"Couldn't check the printings of {unchecked}, so they're included.")
            annotate_release_dates(found, language)
            return found, (" ".join(notes) or None)
    return [], None
 
 
# --- Progressive search (picker page fills in as pages arrive) -----------------

def _strict_filter(candidates, set_name, card_number, name):
    """Like _filter_candidates, but never skips a set/number filter. Needed when
    filtering one page at a time, where "nothing matched" just means "not on
    this page"."""
    out = _filter_candidates(candidates, None, None, name)
    if card_number:
        want = _norm_number(card_number)
        out = [c for c in out if _norm_number(c["number"]) == want]
    if set_name:
        want = set_name.strip().lower()
        out = [c for c in out if c["set_name"]
               and (want in c["set_name"].lower() or c["set_name"].lower() in want)]
    return out


SEARCH_BATCH_SIZE = 4    # cards sent to the picker page at a time


def _printing_batches(candidates, printing_filter, session, language):
    """
    Check printings a few cards at a time, yielding (kept, hidden, unchecked)
    every SEARCH_BATCH_SIZE kept cards instead of waiting for the whole page.
    Cards are yielded in their original order. Without a printing filter there's
    nothing to check, so everything comes out at once.
    """
    if not printing_filter:
        yield list(candidates), 0, 0
        return
    pool = ThreadPoolExecutor(max_workers=PRINTING_CHECK_WORKERS)
    try:
        futures = [pool.submit(filter_candidates_by_printing, [c], printing_filter,
                               session, language) for c in candidates]
        deadline = time.time() + PRINTING_CHECK_TIMEOUT_SECONDS
        kept, hidden, unchecked = [], 0, 0
        for c, fut in zip(candidates, futures):
            try:
                k, h, u = fut.result(timeout=max(0, deadline - time.time()))
            except FuturesTimeout:
                k, h, u = [c], 0, 1  # out of time: keep the card, unchecked
            kept += k
            hidden += h
            unchecked += u
            if len(kept) >= SEARCH_BATCH_SIZE:
                yield kept, hidden, unchecked
                kept, hidden, unchecked = [], 0, 0
        if kept or hidden or unchecked:
            yield kept, hidden, unchecked
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


def search_batch(name, set_name=None, card_number=None, printing_filter=None,
                 language=DEFAULT_LANGUAGE, cursor=(0, 0, False)):
    """
    One page of search results, filtered and yielded in small batches.
    Stateless, so any gunicorn worker can serve the next page.
    cursor = (query index, page, query has matched before).
    Yields ("cards", candidates, hidden, unchecked) as they're ready, then
    ("end", next_cursor or None). Results keep TCGPlayer's order: market price,
    high to low.
    """
    queries = list(dict.fromkeys(
        q for q in (build_query(name, set_name), build_query(name)) if q))
    if not queries and card_number:
        queries = [str(card_number)]
    qi, page, matched = cursor
    if not 0 <= qi < len(queries):
        yield "end", None
        return
    max_pages = SEARCH_MAX_PAGES if (name and not card_number) else SEARCH_MAX_PAGES_BROWSE
    s = _shared_session()
    try:
        found, more = _search_page(s, queries[qi], language, page)
    except Exception:
        _reset_shared_session()
        raise
    found = _strict_filter(found, set_name, card_number, name)
    matched = matched or bool(found)
    any_kept = False
    for kept, hidden, unchecked in _printing_batches(found, printing_filter, s, language):
        any_kept = any_kept or bool(kept)
        annotate_release_dates(kept, language)
        yield "cards", kept, hidden, unchecked
    if printing_filter:
        # A query whose cards all lack the printing falls through to the next one.
        matched = cursor[2] or any_kept
    if more and page + 1 < max_pages:
        yield "end", (qi, page + 1, matched)
    elif not matched and qi + 1 < len(queries):
        yield "end", (qi + 1, 0, False)
    else:
        yield "end", None
 
 
def search_products(name, set_name=None, card_number=None):
    """Candidates only (see find_candidates for the explanatory note)."""
    return find_candidates(name, set_name, card_number)[0]
 
 
# From TCGPlayer's categoryfilters endpoint (Pokemon, categoryId=3). Static
# enough to hardcode; names are what listings report in their "printing"
# field, ids are what the sales endpoint's "variants" filter takes.
PRINTING_VARIANT_IDS = {
    "Normal": 10,
    "Holofoil": 11,
    "Reverse Holofoil": 77,
    "1st Edition": 78,
    "1st Edition Holofoil": 79,
    "Unlimited": 122,
    "Unlimited Holofoil": 123,
}
 
def get_catalog_printings(candidate, language=DEFAULT_LANGUAGE, session=None):
    """
    Printings a product has according to TCGPlayer's catalog, independent of
    live listings. Asks the search endpoint "does this product appear when
    filtered to printing X?" for each known printing. Cached.
    Raises TCGScraperError if the answer can't be trusted.
    """
    product_id = int(float(candidate["product_id"]))
    cached = _cached_printings(product_id)
    if cached:
        return set(cached)
    s = session or _session()
    number = str(candidate.get("number") or "").split("/")[0].strip()
    query = build_query(candidate.get("name", ""), None, number)
 
    def has(printing):
        try:
            found = _search_once(s, query, language, max_pages=3, printing=printing)
        except TCGScraperError:
            return None
        return any(c["product_id"] == product_id for c in found)
 
    names = list(PRINTING_VARIANT_IDS)
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = dict(zip(names, pool.map(has, names)))
 
    if any(v is None for v in results.values()):
        raise TCGScraperError(f"Couldn't check catalog printings for product {product_id}.")
    matched = {n for n, v in results.items() if v}
    if len(matched) == len(names):
        # Every printing "matched", so the filter is probably being ignored.
        raise TCGScraperError("Printing filter on search appears to be ignored.")
    _store_printings(product_id, matched, allow_empty=True)
    return matched
 
 
EDITION_CHOICES = [
    ("standard", "Normal"),
    ("reverse", "Reverse"),
    ("1st", "1st Edition"),
]
 
 
def resolve_printing(edition, holofoil=True):
    """
    Turn the UI's edition picklist + Holofoil checkbox into TCGPlayer's exact
    printing name, or None for "no filter".
      Reverse            -> "Reverse Holofoil" (reverse is always holo)
      Unlimited          -> "Unlimited Holofoil" / "Unlimited"
      1st Edition        -> "1st Edition Holofoil" / "1st Edition"
      Standard           -> "Holofoil" / "Normal"  (modern cards, no edition)
    """
    if not edition:
        return None
    if edition == "reverse":
        return "Reverse Holofoil"
    if edition == "1st":
        return "1st Edition Holofoil" if holofoil else "1st Edition"
    if edition in ("standard", "unlimited"):  # "unlimited" kept so old URLs still work
        return "Holofoil|Unlimited Holofoil" if holofoil else "Normal|Unlimited"
    return None
 
 
def _printing_names(printing_filter):
    """A printing filter can name several printings, joined by '|'."""
    return [p.strip() for p in (printing_filter or "").split("|") if p.strip()]
 
 
def printing_label(printing_filter):
    return " or ".join(_printing_names(printing_filter))
 
 
def _matches_printing(listing_printing, printing_filter):
    """Exact (case-insensitive) match against any of the filter's printing
    names. Substring matching doesn't work because "Holofoil" alone is a real
    printing distinct from "Unlimited Holofoil"."""
    if not printing_filter:
        return True
    if not listing_printing:
        return False
    have = listing_printing.strip().lower()
    return any(have == n.lower() for n in _printing_names(printing_filter))
 
 
LISTINGS_PAGE_SIZE = 50
# Listings come back cheapest-first, so deeper pages are only needed when the
# cheapest 50 don't include some condition/printing. Cap the paging so a
# lookup on a hugely popular card can't turn into dozens of requests.
LISTINGS_MAX_PAGES = 6
 
 
# Printings a product has (e.g. ["Normal", "Reverse Holofoil"]), remembered so
# the results page's Printing dropdown can list every option even while one
# printing is selected. Printings per product almost never change, so this is
# only a few hours' cache, mainly to avoid re-learning it on every switch.
PRINTINGS_CACHE_TTL_SECONDS = 6 * 60 * 60
_printings_cache = {}  # product_id -> {"printings": [...], "ts": float}
 
 
PRINTINGS_EMPTY_TTL_SECONDS = 30 * 60  # "no live listings" can change soon; re-check sooner
 
 
def _cached_printings(product_id):
    entry = _printings_cache.get(product_id)
    if entry:
        ttl = PRINTINGS_CACHE_TTL_SECONDS if entry["printings"] else PRINTINGS_EMPTY_TTL_SECONDS
        if (time.time() - entry["ts"]) < ttl:
            return entry["printings"]
    return None
 
 
def _store_printings(product_id, printings, allow_empty=False):
    if printings or allow_empty:
        _printings_cache[product_id] = {"printings": sorted(set(printings)), "ts": time.time()}
 
 
def get_current_listings(product_id, printing_filter=None, language=DEFAULT_LANGUAGE,
                         session=None):
    """
    Fetch current live listings for a product, grouped by condition, with
    the lowest total (price + shipping) per condition.
 
    Listings are fetched cheapest-first and paged until every condition has a
    match (after language/printing filtering), the results run out, or
    LISTINGS_MAX_PAGES is hit. Without paging, a condition or printing whose
    listings are all pricier than the cheapest 50 would wrongly show as
    "No live listings".
 
    Some products (mainly older sets) mix multiple printings under one
    product page. Pass printing_filter as an exact TCGPlayer printing name
    (e.g. "1st Edition Holofoil", "Reverse Holofoil", "Normal"); None
    considers all printings together.
 
    Returns a dict:
      {
        "by_condition": {condition: {...} or None, ...},
        "available_printings": [str, ...],   # every printing the product has,
                                             # even when printing_filter is set
      }
    """
    product_id = int(float(product_id))
    url = LISTINGS_URL.format(product_id=product_id)
    base_payload = {
        "filters": {
            "term": {"sellerStatus": "Live", "channelId": 0},
            "range": {"quantity": {"gte": 1}},
            "exclude": {"channelExclusion": 0},
        },
        "from": 0,
        "size": LISTINGS_PAGE_SIZE,
        "sort": {"field": "price+shipping", "order": "asc"},
        "context": {"cart": {"packages": {}}, "shippingCountry": "US"},
    }
    s = session or _session()
 
    def fetch_page(page, with_printing):
        payload = json.loads(json.dumps(base_payload))
        payload["from"] = page * LISTINGS_PAGE_SIZE
        if with_printing:
            # Server-side filter. Confirmed against the request TCGPlayer's
            # own product page sends when a printing is selected:
            # filters.term.printing = ["<exact printing name>"]. If it's ever
            # rejected we fall back to unfiltered requests plus the
            # client-side check below.
            payload["filters"]["term"]["printing"] = _printing_names(printing_filter)
        return _post_with_retry(s, url, json=payload, timeout=15)
 
    server_filtered = bool(printing_filter)
    resp = fetch_page(0, server_filtered)
    if resp.status_code != 200 and server_filtered:
        server_filtered = False
        resp = fetch_page(0, False)
 
    lowest_by_condition = {c: None for c in CONDITION_ORDER}
    available_printings = set()
    page = 0
    while True:
        if resp.status_code != 200:
            raise TCGScraperError(
                f"Listings request failed ({resp.status_code}) for product {product_id}. "
                f"Response body: {resp.text[:800]}"
            )
        data = resp.json()
        try:
            block = data["results"][0]
            results = block["results"]
        except (KeyError, IndexError, TypeError):
            raise TCGScraperError("Unexpected listings response shape from TCGPlayer.")
 
        # Informational: printings present (from the aggregation when
        # available, plus what we actually saw).
        for agg in (block.get("aggregations") or {}).get("printing", []) or []:
            if agg.get("value"):
                available_printings.add(agg["value"])
        for listing in results:
            if listing.get("printing"):
                available_printings.add(listing["printing"])
 
        for listing in results:
            condition = listing.get("condition")
            if condition not in lowest_by_condition:
                continue
            if not _matches_printing(listing.get("printing"), printing_filter):
                continue
            if _is_foreign_language_listing(listing, language):
                continue
            price = _unwrap_number(listing.get("price", 0))
            shipping = _unwrap_number(listing.get("shippingPrice", 0))
            total = price + shipping
            current = lowest_by_condition[condition]
            if current is None or total < current["lowest_total"]:
                lowest_by_condition[condition] = {
                    "lowest_total": round(total, 2),
                    "price": round(price, 2),
                    "shipping": round(shipping, 2),
                    "seller": listing.get("sellerName", "unknown"),
                    "url": condition_url(product_id, condition, printing_filter),
                    "title": f"View {condition} listings on TCGPlayer",
                }
 
        page += 1
        total_results = _unwrap_number(block.get("totalResults", 0))
        done = (
            len(results) < LISTINGS_PAGE_SIZE
            or all(v is not None for v in lowest_by_condition.values())
            or page >= LISTINGS_MAX_PAGES
            or (total_results and page * LISTINGS_PAGE_SIZE >= total_results)
        )
        if done:
            break
        resp = fetch_page(page, server_filtered)
 
    def discover_all_printings():
        """One unfiltered request, just to learn which printings exist."""
        try:
            r = fetch_page(0, False)
            if r.status_code != 200:
                log.warning("Printings lookup for product %s got HTTP %s", product_id, r.status_code)
                return set()
            blk = r.json()["results"][0]
            found = set()
            for agg in (blk.get("aggregations") or {}).get("printing", []) or []:
                if agg.get("value"):
                    found.add(agg["value"])
            for listing in blk.get("results", []) or []:
                if listing.get("printing"):
                    found.add(listing["printing"])
            return found
        except Exception as e:
            log.warning("Printings lookup for product %s failed: %s", product_id, e)
            return set()  # the dropdown is a nicety; never fail the lookup over it
 
    if not printing_filter or not server_filtered:
        # We saw the product unfiltered (or filtered it ourselves), so this is
        # the complete list.
        _store_printings(product_id, available_printings)
    else:
        # The server-side filter can narrow TCGPlayer's printing breakdown to
        # just the selected printing, leaving nothing to switch to. Use the
        # remembered full list, or learn it with one extra request.
        full = _cached_printings(product_id)
        if full is None:
            full = discover_all_printings() if len(available_printings) <= 1 else set(available_printings)
            _store_printings(product_id, full)
        available_printings |= set(full or ())
 
    return {
        "by_condition": lowest_by_condition,
        "available_printings": sorted(available_printings),
    }
 
 
# Set TCG_DEBUG_SALES=1 to log every sale the app drops, and why.
DEBUG_SALES = os.environ.get("TCG_DEBUG_SALES", "").strip() not in ("", "0")
 
 
def _log_dropped_sale(reason, sale):
    if DEBUG_SALES:
        log.warning("SALE DROPPED (%s): %s | language=%s | variant=%s | date=%s | title=%r",
                    reason, sale.get("condition"), sale.get("language"), sale.get("variant"),
                    (sale.get("orderDate") or "")[:10], sale.get("title"))
 
 
def get_latest_sales(product_id, printing_filter=None, limit_per_condition=15,
                     language=DEFAULT_LANGUAGE, session=None):
    """
    Fetch recent completed sales for a product, grouped by condition.
 
    printing_filter works the same as in get_current_listings. Note: I
    haven't seen a real latestsales response to confirm the exact field
    name TCGPlayer uses for printing on a sale record — this checks a
    couple of likely field names ("printing", "variant"). If sales aren't
    actually being filtered, that's the first thing to check against a
    real response.
 
    Returns: {condition: [ {date, price, shipping, total}, ... ]}
    """
    product_id = int(float(product_id))
    url = LATEST_SALES_URL.format(product_id=product_id)
    lang = resolve_language(language)
    wanted = LANGUAGE_SETTINGS[lang]["listing_language"]
    s = session or _session()
    variant_ids = [PRINTING_VARIANT_IDS[n] for n in _printing_names(printing_filter)
                   if n in PRINTING_VARIANT_IDS]
    # No "languages" filter in the request: it takes numeric ids, and the
    # endpoint returns sales in every language without it. Each sale record
    # carries its own "language" name, so the wanted language is picked out below.
    base = {"conditions": [], "variants": [], "languages": [], "listingType": "All"}
 
    server_filtered = False
    resp = None
    if variant_ids:
        # Server-side filter by variant ids. Fall back to unfiltered (the
        # printing is then checked per sale below) if it's rejected OR comes
        # back empty: the ids are the English category's, so on another
        # product line they can match nothing without raising an error.
        resp = s.post(url, json=dict(base, variants=variant_ids), timeout=15)
        if resp.status_code == 200 and resp.json().get("data"):
            server_filtered = True
        else:
            resp = None
    if resp is None:
        resp = s.post(url, json=base, timeout=15)
    if resp.status_code != 200:
        raise TCGScraperError(
            f"Latest sales request failed ({resp.status_code}) for product {product_id}. "
            f"Response body: {resp.text[:800]}"
        )
 
    raw_sales = resp.json().get("data", [])
    sales = []
    for x in raw_sales:
        if (x.get("language") or wanted).lower() == wanted.lower():
            sales.append(x)
        else:
            _log_dropped_sale("language", x)
    if DEBUG_SALES:
        log.warning("Sales for product %s: %s returned, %s in %s (server variant filter: %s, "
                    "TCG_AUTH_TICKET set: %s)",
                    product_id, len(raw_sales), len(sales), wanted, server_filtered,
                    bool(os.environ.get("TCG_AUTH_TICKET", "").strip()))
    if not sales:
        log.info("No %s sales found for product %s (printing=%s)", wanted, product_id, printing_filter)
 
    foreign_pattern = foreign_language_pattern(lang)
    by_condition = {c: [] for c in CONDITION_ORDER}
    for sale in sales:
        condition = sale.get("condition")
        if condition not in by_condition:
            _log_dropped_sale("unknown condition", sale)
            continue
        # Sellers sometimes list another language's card under this one and say
        # so in the listing title ("[Korean] ..."). Drop those, the same way
        # listings are filtered: English drops every other language, Japanese
        # drops everything except Japanese.
        if foreign_pattern.search(sale.get("title") or ""):
            _log_dropped_sale("title names another language", sale)
            continue
        if len(by_condition[condition]) >= limit_per_condition:
            _log_dropped_sale("over per-condition limit", sale)
            continue
        # Only filter client-side if the server didn't already, and only if
        # the sale record actually reports a printing (unconfirmed field).
        sale_printing = sale.get("printing") or sale.get("variant")
        if not server_filtered and sale_printing and not _matches_printing(sale_printing, printing_filter):
            _log_dropped_sale("printing", sale)
            continue
        # Using the same unwrap helper here defensively — the sales endpoint
        # hasn't been confirmed against a real response, but the listings
        # endpoint's plain-vs-wrapped-number inconsistency makes it worth
        # guarding against here too.
        price = _unwrap_number(sale.get("purchasePrice", 0))
        shipping = _unwrap_number(sale.get("shippingPrice", 0))
        usd_total = round(price + shipping, 2)
        by_condition[condition].append({
            "date": sale.get("orderDate", ""),
            "price": round(price, 2),
            "shipping": round(shipping, 2),
            "usd_total": usd_total,
            "total": usd_total,
        })
    return by_condition
 
 
def lookup_card(name, set_name=None, card_number=None, printing_filter=None,
                language=DEFAULT_LANGUAGE):
    """
    High-level helper: search, and if there's a single clear match, fetch
    full details. Returns either:
      {"status": "ambiguous", "candidates": [...], "note": str|None}
      {"status": "not_found", "hidden_by_printing": int}  # cards found but lacking the printing
      {"status": "single", "candidate": {...}, "note": str|None}
    A single match is NOT fetched here; the card page loads listings and sales
    itself (see get_card_details).
    """
    report = {}
    candidates, note = find_candidates(name, set_name, card_number,
                                       printing_filter=printing_filter, report=report,
                                       language=language)
    if not candidates:
        return {"status": "not_found", "hidden_by_printing": report.get("hidden", 0)}
    if len(candidates) > 1:
        return {"status": "ambiguous", "candidates": candidates, "note": note}
    return {"status": "single", "candidate": candidates[0], "note": note}
 
 
def get_card_details(candidate, printing_filter=None, language=DEFAULT_LANGUAGE):
    """Given one candidate dict (from search_products), fetch listings + sales."""
    product_id = candidate["product_id"]
    s = _shared_session()
    # The two requests don't depend on each other, so run them side by side.
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_listings = pool.submit(get_current_listings, product_id, printing_filter,
                                     language, s)
            f_sales = pool.submit(get_latest_sales, product_id, printing_filter,
                                  language=language, session=s)
            listings_result = f_listings.result()
            sales = f_sales.result()
    except Exception:
        _reset_shared_session()  # don't keep reusing a session that just failed
        raise
    available = listings_result["available_printings"]
    if not available:
        # No listings to learn printings from: use TCGPlayer's catalog.
        try:
            available = sorted(get_catalog_printings(candidate, language, s))
        except Exception as e:
            log.warning("Catalog printings lookup failed for %s: %s", product_id, e)
            # No listings and no catalog answer: attach the printing that was selected.
            names = _printing_names(printing_filter)
            available = names[:1]
    return {
        "status": "ok",
        "product": candidate,
        "listings": listings_result["by_condition"],
        "available_printings": available,
        "sales": sales,
    }
