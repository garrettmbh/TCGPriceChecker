# version: 2026-12-19 | 4534a76f
"""
Flask app: search a Pokemon card by name/set/number/holo type, show its
image, current lowest price+shipping per condition, and recent sales.

Run locally:
    pip install -r requirements.txt
    python app.py

Then open http://127.0.0.1:5075 on your Mac, or http://<your-mac's-lan-ip>:5075
from your phone (same wifi network) — see README for finding your LAN IP.

For a public deployment (e.g. Northflank), see Dockerfile and README.md —
gunicorn runs this app there instead of the __main__ block below, and
APP_USERNAME/APP_PASSWORD add a login page.
"""

import json
import os
import re
import secrets
import copy
from datetime import timedelta

from datetime import datetime, timezone

from flask import (Flask, Response, jsonify, render_template, request, redirect, url_for,
                   session, stream_with_context)
import ebay
import price_tracker
import pricing
import saved
import tcg_scraper
import version
import logging

app = Flask(__name__)
logging.basicConfig(level=logging.INFO)

# Session-based login. Set APP_USERNAME and APP_PASSWORD (e.g. in
# Northflank's runtime variables) to require a login for every page — this
# app makes outbound requests to TCGPlayer using your dummy account's
# cookie, so a public URL should not be left open to anyone who finds it.
# Unset locally (both empty), this is a no-op and every route is open.
#
# This replaced HTTP Basic Auth, which mobile browsers (Safari especially)
# tend to forget far sooner than desktop ones, forcing repeated logins.
# A session cookie, by contrast, persists for SESSION_LIFETIME_DAYS below.
_APP_USERNAME = os.environ.get("APP_USERNAME", "")
_APP_PASSWORD = os.environ.get("APP_PASSWORD", "")
SESSION_LIFETIME_DAYS = 30

# Signs the session cookie. If APP_SECRET_KEY isn't set, a random key is
# generated at startup instead — the app still works, but every restart
# (including a redeploy) invalidates existing sessions, logging everyone
# out. Set APP_SECRET_KEY in Northflank to avoid that; see README.
app.secret_key = os.environ.get("APP_SECRET_KEY") or secrets.token_hex(32)
app.permanent_session_lifetime = timedelta(days=SESSION_LIFETIME_DAYS)
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
# Northflank serves this over HTTPS, so the cookie should require it there.
# For local http:// testing with auth enabled, set SESSION_COOKIE_SECURE=0.
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "1") != "0"

# Background thread: re-checks every saved card's lowest listings every 8 hours
# (see price_tracker.py). Set PRICE_TRACKER_ENABLED=0 to turn it off.
price_tracker.start()


def _auth_enabled():
    return bool(_APP_USERNAME and _APP_PASSWORD)


@app.context_processor
def _inject_auth_state():
    # Lets every template show/hide a "Log out" link without passing this
    # through each individual render_template() call.
    return {"logged_in": _auth_enabled() and bool(session.get("authenticated")),
            "app_version": version.info()}


@app.before_request
def _require_login():
    if not _auth_enabled():
        return None  # auth not configured — every route is open
    if request.endpoint in ("login", "static"):
        return None
    if not session.get("authenticated"):
        dest = request.full_path if request.query_string else request.path
        return redirect(url_for("login", next=dest))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    if not _auth_enabled():
        return redirect(url_for("index"))
    error = None
    next_url = request.values.get("next", "") or url_for("index")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("index")  # only ever redirect within this site
    if request.method == "POST":
        username = request.form.get("username", "")
        password = request.form.get("password", "")
        if (
            secrets.compare_digest(username, _APP_USERNAME)
            and secrets.compare_digest(password, _APP_PASSWORD)
        ):
            session.clear()
            session["authenticated"] = True
            session.permanent = True
            return redirect(next_url)
        error = "Incorrect username or password."
    return render_template("login.html", error=error, next=next_url)


@app.route("/logout", methods=["GET", "POST"])
def logout():
    session.clear()
    return redirect(url_for("login") if _auth_enabled() else url_for("index"))


@app.route("/version", methods=["GET"])
def version_info():
    """What this deployment is running: app version, git commit, and every
    source file's "version: DATE | HASH" header (compare with `python3 stamp.py --report`)."""
    return jsonify(**version.info(), files=version.file_stamps())


# Very small in-memory cache so re-loading a result page (or two people
# looking up the same card) doesn't hammer TCGPlayer. Keyed by product_id.
_details_cache = {}
CACHE_TTL_SECONDS = 300

import time


def _get_cached_details(candidate, printing_filter=None, language="en"):
    cache_key = (candidate["product_id"], printing_filter, language)
    now = time.time()

    cached = _details_cache.get(cache_key)

    if cached and (now - cached["ts"]) < CACHE_TTL_SECONDS:
        # Never give the presentation layer the object stored in the cache.
        # pricing.enrich_sales() mutates the returned data.
        return copy.deepcopy(cached["data"])

    data = tcg_scraper.get_card_details(
        candidate,
        printing_filter=printing_filter,
        language=language,
    )

    # Store an untouched copy of the raw TCGPlayer data.
    _details_cache[cache_key] = {
        "ts": now,
        "data": copy.deepcopy(data),
    }

    # Return a separate object that the pricing layer can safely mutate.
    return copy.deepcopy(data)


_PRINTING_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 '&.()/-]{0,39}$")


def _parse_known_printings(raw):
    """
    Printings the previous page already knew this card has, carried along in
    the Printing dropdown's form so switching never shrinks the dropdown to
    just the selected printing. Only used to fill the dropdown, so it's
    sanitized rather than trusted.
    """
    names = []
    for part in (raw or "").split("|"):
        part = part.strip()
        if _PRINTING_NAME_RE.match(part) and part not in names:
            names.append(part)
        if len(names) >= 12:
            break
    return names


def _with_market_totals(candidates):
    """
    Adds market_total to each picker candidate: TCGPlayer's market price (USD)
    converted to CAD and scaled by the NY sales tax, the same "Total" the
    results page shows. The original USD figure stays in market_price.
    """
    rate = pricing.get_usd_to_cad_rate()
    out = []
    for c in candidates:
        c = dict(c)
        usd = c.get("market_price")
        c["market_total"] = pricing.usd_to_totals(usd, rate)["total"] if usd else None
        out.append(c)
    return out


def _float_or_none(value):
    try:
        n = float(value)
        return n if n > 0 else None
    except (TypeError, ValueError):
        return None


def _int_or_none(value):
    try:
        return int(value) if value not in (None, "") else None
    except (TypeError, ValueError):
        return None


def _candidate_from_args(product_id):
    return {
        "product_id": product_id,
        "name": request.args.get("name", ""),
        "set_name": request.args.get("set_name", ""),
        "number": request.args.get("card_number", ""),
        # Carried along only so the Save button / saved list have them.
        "rarity": request.args.get("rarity", ""),
        "market_price": _float_or_none(request.args.get("market_price")),
        "set_id": _int_or_none(request.args.get("set_id")),
        "image_url": f"https://tcgplayer-cdn.tcgplayer.com/product/{product_id}_200w.jpg",
        "url": f"https://www.tcgplayer.com/product/{product_id}",
    }


def _ebay_shell(product, language, printing=None):
    """Template variables for the eBay tab's initial 'loading' state."""
    query = ebay.build_query(product["name"], product["number"], language,
                             product.get("set_name"), printing)
    return dict(
        ebay_panel_url=url_for("card_ebay_panel", product_id=product["product_id"],
                               name=product["name"], set_name=product.get("set_name") or "",
                               card_number=product["number"], language=language,
                               printing=printing or ""),
        # POST target for the Approve / Reject buttons (language + printing ride in the query string).
        ebay_review_url=url_for("card_ebay_review", product_id=product["product_id"],
                                language=language, printing=printing or ""),
        ebay_query_text=query,
        ebay_search_url=ebay.search_url(query, language),
        ebay_condition_order=ebay.CONDITION_ORDER,
        sold_message=ebay.SOLD_UNAVAILABLE_MESSAGE,
        sold_links=ebay.sold_search_urls(query, None, language),
    )


# --- Saved cards -------------------------------------------------------------

def _current_user():
    """Saved cards belong to the logged-in account. With login turned off
    (local runs) everything goes in one shared list."""
    return _APP_USERNAME if _auth_enabled() else "local"


def _save_vars(product, printing=None):
    return dict(is_saved=saved.is_saved(_current_user(), product["product_id"], printing or ""))


@app.route("/saved/toggle", methods=["POST"])
def saved_toggle():
    """Adds the card (in the given printing) to the account's saved list, or removes
    it if it's already there. Returns {"saved": true|false} for the button."""
    product_id = _int_or_none(request.form.get("product_id"))
    if not product_id:
        return jsonify(error="Missing product_id"), 400
    printing = request.form.get("printing", "").strip()
    user = _current_user()
    if saved.is_saved(user, product_id, printing):
        saved.remove(user, product_id, printing)
        return jsonify(saved=False)
    card = {
        "product_id": product_id,
        "name": request.form.get("name", ""),
        "set_name": request.form.get("set_name", ""),
        "number": request.form.get("card_number", ""),
        "rarity": request.form.get("rarity", ""),
        "set_id": _int_or_none(request.form.get("set_id")),
        "market_price": _float_or_none(request.form.get("market_price")),
        "printing": printing,
        "language": tcg_scraper.resolve_language(request.form.get("language", "")),
    }
    saved.add(user, card)
    price_tracker.snapshot_async(card)  # so its prices show on the account page right away
    return jsonify(saved=True)


_CONDITION_ABBREVIATIONS = {
    "Near Mint": "NM",
    "Lightly Played": "LP",
    "Moderately Played": "MP",
    "Heavily Played": "HP",
    "Damaged": "DM",
}


@app.route("/account", methods=["GET"])
def account():
    rows = saved.list_cards(_current_user())
    latest = saved.latest_prices()          # newest stored lowest listings per saved card
    lows = saved.low_prices()               # 30-day and all-time lows from the same history
    rate = pricing.get_usd_to_cad_rate()

    def total(usd):
        return pricing.usd_to_totals(usd, rate)["total"] if usd else None

    candidates = []
    for r in rows:
        try:
            saved_dt = datetime.fromisoformat(r["saved_at"])
        except ValueError:
            saved_dt = datetime.now(timezone.utc)
        # Lowest stored listing per condition, shown as Total (CAD x NY tax), like the results page.
        key = (r["product_id"], r["printing"], r["language"])
        snap = latest.get(key)
        price_rows = []
        for cond in tcg_scraper.CONDITION_ORDER:
            usd = snap["conditions"].get(cond) if snap else None
            low = lows.get(key, {}).get(cond, {})
            price_rows.append({
                "name": cond,
                "abbr": _CONDITION_ABBREVIATIONS[cond],
                "css": "cond-" + cond.lower().replace(" ", "-"),
                "total": total(usd),
                "low_30d": total(low.get("recent")),
                "low_all": total(low.get("all")),
                # Compared in USD, so exchange-rate moves can't change the answer.
                "is_all_time_low": bool(usd) and usd <= low.get("all", usd),
            })
        candidates.append({
            "product_id": r["product_id"],
            "name": r["name"],
            "set_name": r["set_name"],
            "number": r["number"],
            "rarity": r["rarity"],
            "set_id": r["set_id"],
            "market_price": r["market_price"],
            "printing": r["printing"],
            "language": r["language"],
            "saved_at": r["saved_at"],
            "saved_ts": int(saved_dt.timestamp()),
            "saved_date": saved_dt.date().isoformat(),
            "image_url": f"https://tcgplayer-cdn.tcgplayer.com/product/{r['product_id']}_200w.jpg",
            "price_rows": price_rows,
            "near_mint_total": price_rows[0]["total"],   # the sort key (Near Mint is first)
            "prices_checked_at": snap["checked_at"] if snap else None,
        })
    # Release dates are looked up per language (English and Japanese sets are
    # separate TCGPlayer categories).
    for lang in {c["language"] for c in candidates}:
        annotate = [c for c in candidates if c["language"] == lang]
        tcg_scraper.annotate_release_dates(annotate, lang)
    return render_template("account.html", candidates=_with_market_totals(candidates))


@app.route("/card/<int:product_id>/ebay", methods=["GET"])
def card_ebay_panel(product_id):
    """HTML fragment for the eBay tab. The results page fetches this in the
    background as soon as it loads."""
    candidate = _candidate_from_args(product_id)
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    printing = request.args.get("printing", "").strip() or None
    shell = _ebay_shell(candidate, language, printing)
    query = shell["ebay_query_text"]

    listings = {label: None for label in ebay.CONDITION_ORDER}
    ebay_error, approximate, condition_values = None, False, {}
    reviewed = []
    rate = pricing.get_usd_to_cad_rate()
    try:
        # Listings the user already approved / rejected for this card. Ones that have ended
        # are forgotten here; the rest are shown in the "Reviewed listings" section.
        try:
            reviews = saved.get_reviews(product_id)
        except Exception:
            app.logger.exception("Could not read eBay listing reviews")  # the tab still works without them
            reviews = []
        reviewed, gone = ebay.load_reviewed(reviews, language, printing) if reviews else ([], [])
        if gone:
            saved.delete_reviews(product_id, gone)
            reviews = [r for r in reviews if r["item_id"] not in gone]
        verdicts = {r["item_id"]: r["verdict"] for r in reviews}

        data = ebay.get_lowest_listings(query, language, printing, candidate, reviews=verdicts)
        listings, approximate = data["by_condition"], data["approximate"]
        condition_values = data.get("condition_values") or {}
    except ebay.EbayNotConfigured:
        ebay_error = ("eBay isn't set up yet. Add the EBAY_CLIENT_ID and "
                      "EBAY_CLIENT_SECRET environment variables (see the README).")
    except ebay.EbayError as e:
        ebay_error = f"eBay lookup failed: {e}"

    listings = pricing.enrich_listings(listings, rate, tax_rate_for=ebay.tax_rate_for_listing)
    # Same Total (CAD + tax by seller country) as the table, for the review photo note
    # and the reviewed section.
    for l in listings.values():
        if l and l.get("needs_review"):
            tax = ebay.tax_rate_for_listing(l)
            l["next_median_total"] = pricing.usd_to_totals(l["next_median"], rate, tax)["total"]
    for r in reviewed:
        l = r["listing"]
        conv = pricing.usd_to_totals(l["lowest_total"], rate, ebay.tax_rate_for_listing(l))
        l.update(usd=conv["usd"], cad=conv["cad"], total=conv["total"],
                 tax_rate=ebay.tax_rate_for_listing(l))
    reviewed.sort(key=lambda r: r["listing"]["total"])

    shell["sold_links"] = ebay.sold_search_urls(query, condition_values, language)
    return render_template(
        "_ebay_panel.html", loading=False, listings=listings, fx_rate=rate,
        ebay_error=ebay_error, ebay_approximate=approximate, language=language,
        reviewed=reviewed, **shell)


_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9|_-]{1,80}$")  # eBay ids look like v1|187950848427|0


@app.route("/card/<int:product_id>/ebay/review", methods=["POST"])
def card_ebay_review(product_id):
    """Approve or reject one eBay listing's photo for this card. A new verdict is stored
    with a copy of the listing; a repeat flips the stored one (Approve <-> Reject)."""
    item_id = request.form.get("item_id", "").strip()
    verdict = request.form.get("verdict", "").strip()
    if not _ITEM_ID_RE.match(item_id) or verdict not in ("approved", "rejected"):
        return jsonify(error="Bad request"), 400
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    printing = request.args.get("printing", "").strip() or None
    if not saved.get_review(product_id, item_id):
        try:
            snapshot = ebay.listing_snapshot(item_id, language, printing)
        except ebay.EbayItemGone:
            return jsonify(error="That listing has ended."), 410
        except ebay.EbayError as e:
            return jsonify(error=str(e)), 502
        saved.set_review(product_id, item_id, verdict,
                         request.form.get("condition", "").strip()[:60], json.dumps(snapshot))
    else:
        saved.set_review(product_id, item_id, verdict)
    return jsonify(ok=True, verdict=verdict)


@app.route("/", methods=["GET"])
def index():
    return render_template("index.html", edition="standard", holofoil=True, language="en",
                           edition_choices=tcg_scraper.EDITION_CHOICES,
                           language_choices=tcg_scraper.LANGUAGE_CHOICES)


def _more_url(name, set_name, card_number, printing, language, cursor):
    return url_for("search_more", name=name, set_name=set_name or "",
                   card_number=card_number or "", printing=printing or "", language=language,
                   qi=cursor[0], page=cursor[1], matched=int(cursor[2]))


@app.route("/search/more", methods=["GET"])
def search_more():
    """
    The next page of picker results, streamed as one JSON object per line so
    cards show up in small batches while their printings are still being checked:
      {"type": "cards", "html": ..., "hidden": n, "unchecked": n, "note": ...}
      {"type": "end", "next_url": url or null}
      {"type": "error"}  (failed partway through)
    """
    name = request.args.get("name", "").strip()
    set_name = request.args.get("set_name", "").strip() or None
    card_number = request.args.get("card_number", "").strip() or None
    printing = request.args.get("printing", "").strip() or None
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    cursor = (_int_or_none(request.args.get("qi")) or 0,
              max(0, min(_int_or_none(request.args.get("page")) or 0,
                         tcg_scraper.SEARCH_MAX_PAGES_BROWSE - 1)),
              request.args.get("matched") == "1")

    def line(event):
        if event[0] == "end":
            nxt = event[1]
            data = {"type": "end",
                    "next_url": (_more_url(name, set_name, card_number, printing, language, nxt)
                                 if nxt else None)}
        else:
            _, found, hidden, unchecked = event
            note = None
            if found and cursor[0]:  # fell through from "name + set" to name only
                note = (f'No results for "{tcg_scraper.build_query(name, set_name)}", so these '
                        f'are results for "{tcg_scraper.build_query(name)}".')
            data = {"type": "cards", "note": note, "hidden": hidden, "unchecked": unchecked,
                    "html": render_template("_candidates.html",
                                            candidates=_with_market_totals(found),
                                            printing=printing, language=language)}
        return json.dumps(data) + "\n"

    # Get the first batch before responding, so a failed search is still a 502.
    try:
        events = tcg_scraper.search_batch(
            name, set_name, card_number, printing, language, cursor)
        first = next(events)
    except Exception:
        app.logger.exception("Loading more results failed")
        return jsonify(error="Couldn't load more results."), 502

    def stream():
        try:
            yield line(first)
            for event in events:
                yield line(event)
        except Exception:
            app.logger.exception("Loading more results failed partway")
            yield json.dumps({"type": "error"}) + "\n"

    return Response(stream_with_context(stream()), mimetype="application/x-ndjson",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@app.route("/search", methods=["GET"])
def search():
    name = request.args.get("pokemon_card_name", "").strip()
    set_name = request.args.get("set_name", "").strip() or None
    card_number = request.args.get("pokemon_card_number", "").strip() or None
    edition = request.args.get("edition", "").strip() or "standard"
    # Hidden "0" + checkbox "1" share the name; unchecked sends only the "0".
    # Absent entirely (e.g. hand-typed URL) defaults to checked.
    holo_values = request.args.getlist("holofoil")
    holofoil = (holo_values[-1] == "1") if holo_values else True
    printing = tcg_scraper.resolve_printing(edition, holofoil)
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    form_state = dict(name=name, set_name=set_name, card_number=card_number,
                      edition=edition, holofoil=holofoil, language=language,
                      edition_choices=tcg_scraper.EDITION_CHOICES,
                      language_choices=tcg_scraper.LANGUAGE_CHOICES)

    if not (name or set_name or card_number):
        return render_template("index.html", error="Enter a card name, set name, or card number.",
                               **form_state)

    # Show the picker immediately and let the page pull results in. "full=1" is
    # the old all-at-once search, used when that finds nothing (it loosens the
    # set/number filters and explains empty results).
    if request.args.get("full") != "1":
        args = request.args.to_dict(flat=False)
        args["full"] = "1"
        return render_template(
            "disambiguate.html", candidates=[], search_note=None,
            more_url=_more_url(name, set_name, card_number, printing, language, (0, 0, False)),
            full_url=url_for("search", **args),
            name=name, set_name=set_name, card_number=card_number,
            printing=printing, language=language,
            printing_label=tcg_scraper.printing_label(printing))

    try:
        result = tcg_scraper.lookup_card(name, set_name, card_number,
                                             printing_filter=printing, language=language)
    except tcg_scraper.TCGScraperError as e:
        return render_template("index.html", error=str(e), **form_state)

    if result["status"] == "not_found":
        hidden = result.get("hidden_by_printing", 0)
        if hidden and printing:
            error = (f"Found {hidden} matching card{'s' if hidden != 1 else ''}, but none have a "
                     f"{tcg_scraper.printing_label(printing)} printing. Try a different printing.")
        else:
            error = "No matching card found. Try loosening the search (fewer fields) or a different printing."
        return render_template("index.html", error=error, **form_state)

    if result["status"] == "ambiguous":
        return render_template(
            "disambiguate.html",
            candidates=_with_market_totals(result["candidates"]),
            search_note=result.get("note"),
            name=name, set_name=set_name, card_number=card_number,
            printing=printing, language=language,
        )

    # Exactly one match: go straight to its card page, which loads listings and
    # sales in the background (same path as clicking a card in the picker).
    c = result["candidate"]
    return redirect(url_for(
        "card_detail", product_id=c["product_id"], name=c["name"], set_name=c["set_name"],
        card_number=c["number"], printing=c.get("matched_printing") or printing,
        language=language, rarity=c["rarity"],
        market_price=c["market_price"], set_id=c["set_id"], note=result.get("note")))


@app.route("/card/<int:product_id>", methods=["GET"])
def card_detail(product_id):
    """Card page shell: header, tabs, save button. Nothing is fetched from
    TCGPlayer here; the page loads the TCGPlayer panel (/card/<id>/tcg) and the
    eBay panel (/card/<id>/ebay) in the background."""
    printing = request.args.get("printing", "").strip() or None
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    source = "ebay" if request.args.get("source") == "ebay" else "tcgplayer"
    candidate = _candidate_from_args(product_id)
    note = request.args.get("note", "").strip()[:300] or None

    tcg_panel_url = url_for(
        "card_tcg_panel", product_id=product_id, name=candidate["name"],
        set_name=candidate["set_name"], card_number=candidate["number"],
        printing=printing or "", printings=request.args.get("printings", ""),
        language=language, rarity=candidate["rarity"],
        market_price=candidate["market_price"], set_id=candidate["set_id"])

    return render_template(
        "results.html",
        product=candidate,
        product_url=tcg_scraper.product_url(product_id, printing),
        printing_filter=printing,
        search_note=note,
        condition_order=tcg_scraper.CONDITION_ORDER,
        language=language,
        initial_tab=source,
        tcg_panel_url=tcg_panel_url,
        **_save_vars(candidate, printing),
        **_ebay_shell(candidate, language, printing),
    )


def _price_history(product_id, printing, language, rate):
    """Chart data for a saved card, or None if it isn't saved. Values are the same
    Total (CAD x NY tax) the rest of the tab shows; None = no listing at that check."""
    if not saved.is_saved(_current_user(), product_id, printing or ""):
        return None
    series = {abbr: [] for abbr in _CONDITION_ABBREVIATIONS.values()}
    for checked_at, cond, usd in saved.price_series(product_id, printing or "", language):
        abbr = _CONDITION_ABBREVIATIONS.get(cond)
        try:
            dt = datetime.fromisoformat(checked_at)
        except ValueError:
            continue
        if abbr is None:
            continue
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        total = pricing.usd_to_totals(usd, rate)["total"] if usd else None
        series[abbr].append([int(dt.timestamp() * 1000), total])
    return {"series": series}


@app.route("/card/<int:product_id>/tcg", methods=["GET"])
def card_tcg_panel(product_id):
    """HTML fragment for the TCGPlayer tab (printing bar, lowest listings,
    recent sales). The card page fetches this in the background."""
    printing = request.args.get("printing", "").strip() or None
    known_printings = _parse_known_printings(request.args.get("printings"))
    language = tcg_scraper.resolve_language(request.args.get("language", ""))
    candidate = _candidate_from_args(product_id)
    rate = pricing.get_usd_to_cad_rate()
    common = dict(loading=False, product=candidate, printing_filter=printing, language=language,
                  condition_order=tcg_scraper.CONDITION_ORDER, fx_rate=rate)

    try:
        result = _get_cached_details(candidate, printing, language)
    except tcg_scraper.TCGScraperError as e:
        return render_template("_tcg_panel.html", tcg_error=str(e), listings={}, sales={},
                               sales_stats={}, available_printings=[], **common)

    listings = pricing.enrich_listings(result["listings"], rate)
    sales, sales_stats = pricing.enrich_sales(result["sales"], rate)
    listings = pricing.add_listing_diffs(listings, sales_stats)
    # The dropdown must list every printing the card has, even when TCGPlayer
    # narrows its own list to the selected one: add back what the page we came
    # from already knew.
    available_printings = sorted(set(result["available_printings"]) | set(known_printings))
    return render_template("_tcg_panel.html", tcg_error=None, listings=listings, sales=sales,
                           sales_stats=sales_stats, available_printings=available_printings,
                           price_history=_price_history(product_id, printing, language, rate),
                           **common)


if __name__ == "__main__":
    # Local development only. In the Docker/Northflank deployment, gunicorn
    # runs the app instead (see Dockerfile) — this block never executes there.
    # host="0.0.0.0" makes it reachable from your phone on the same LAN.
    app.run(host="0.0.0.0", port=5075, debug=True)
