# version: 2026-12-19 | 882b564f
"""
saved.py

Per-account list of saved cards. A card is saved per printing: the same
product can be saved once for each printing (e.g. Normal and Reverse Holofoil).

Storage backend:
  * DATABASE_URL (or POSTGRES_URI) set  -> PostgreSQL (e.g. a Northflank managed addon)
  * otherwise                           -> a local SQLite file (SAVED_DB_PATH, default
                                           "saved_cards.db" next to this file), fine for
                                           running on your own machine.
Only this module knows which one is in use; app.py just calls the functions below.
"""
import os
import sqlite3
import threading
from contextlib import closing
from datetime import datetime, timedelta, timezone

DATABASE_URL = (os.environ.get("DATABASE_URL") or os.environ.get("POSTGRES_URI") or "").strip()
USE_POSTGRES = bool(DATABASE_URL)
SQLITE_PATH = os.environ.get("SAVED_DB_PATH") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "saved_cards.db")

if USE_POSTGRES:
    import psycopg2
    import psycopg2.extras

_PH = "%s" if USE_POSTGRES else "?"   # query placeholder style

_init_lock = threading.Lock()
_initialized = False

_COLUMNS = """
    username     TEXT    NOT NULL,
    product_id   INTEGER NOT NULL,
    name         TEXT    NOT NULL DEFAULT '',
    set_name     TEXT    NOT NULL DEFAULT '',
    number       TEXT    NOT NULL DEFAULT '',
    rarity       TEXT    NOT NULL DEFAULT '',
    set_id       INTEGER,
    market_price DOUBLE PRECISION,
    printing     TEXT    NOT NULL DEFAULT '',
    language     TEXT    NOT NULL DEFAULT 'en',
    saved_at     TEXT    NOT NULL,
    PRIMARY KEY (username, product_id, printing)
"""
_SCHEMA = f"CREATE TABLE IF NOT EXISTS saved_cards ({_COLUMNS})"

# One row per card/printing/language/condition per price check. lowest_total is
# USD (price + shipping) and NULL when that condition had no listing.
_HISTORY_SCHEMA = """CREATE TABLE IF NOT EXISTS price_history (
    product_id   INTEGER NOT NULL,
    printing     TEXT    NOT NULL DEFAULT '',
    language     TEXT    NOT NULL DEFAULT 'en',
    checked_at   TEXT    NOT NULL,
    cond         TEXT    NOT NULL,
    lowest_total DOUBLE PRECISION,
    price        DOUBLE PRECISION,
    shipping     DOUBLE PRECISION,
    PRIMARY KEY (product_id, printing, language, checked_at, cond)
)"""
_HISTORY_INDEX = "CREATE INDEX IF NOT EXISTS price_history_time ON price_history (checked_at)"
_STATE_SCHEMA = "CREATE TABLE IF NOT EXISTS tracker_state (key TEXT PRIMARY KEY, value TEXT NOT NULL)"

# Manual photo review of eBay listings: one row per product + eBay item. verdict is
# 'approved' (the photo is this card) or 'rejected' (it isn't). snapshot is the listing
# as JSON at review time, only used for display when eBay can't be reached. A row is
# deleted once its listing has ended (see ebay.load_reviewed).
_REVIEW_SCHEMA = """CREATE TABLE IF NOT EXISTS ebay_listing_reviews (
    product_id  INTEGER NOT NULL,
    item_id     TEXT    NOT NULL,
    verdict     TEXT    NOT NULL,
    cond        TEXT    NOT NULL DEFAULT '',
    snapshot    TEXT    NOT NULL DEFAULT '{}',
    reviewed_at TEXT    NOT NULL,
    PRIMARY KEY (product_id, item_id)
)"""

_COPY_COLUMNS = ("username, product_id, name, set_name, number, rarity, set_id, "
                 "market_price, printing, language, saved_at")


def _norm_printing(printing):
    return (printing or "").strip()


def _migrate_primary_key(conn):
    """
    Older databases have PRIMARY KEY (username, product_id), which allows only
    one saved row per card. Widen it to include printing. Existing rows keep
    their printing value, so nothing is lost. Safe to run repeatedly.
    """
    if USE_POSTGRES:
        cur = _execute(conn, """
            SELECT a.attname AS col
            FROM pg_index i
            JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = ANY(i.indkey)
            WHERE i.indrelid = 'saved_cards'::regclass AND i.indisprimary""")
        pk_cols = {r["col"] for r in cur.fetchall()}
        if "printing" not in pk_cols:
            _execute(conn, "ALTER TABLE saved_cards DROP CONSTRAINT IF EXISTS saved_cards_pkey")
            _execute(conn, "ALTER TABLE saved_cards ADD PRIMARY KEY (username, product_id, printing)")
            conn.commit()
    else:
        info = conn.execute("PRAGMA table_info(saved_cards)").fetchall()
        pk_cols = {r["name"] for r in info if r["pk"]}
        if "printing" not in pk_cols:
            conn.execute("ALTER TABLE saved_cards RENAME TO saved_cards_old")
            conn.execute(f"CREATE TABLE saved_cards ({_COLUMNS})")
            conn.execute(f"INSERT INTO saved_cards ({_COPY_COLUMNS}) "
                         f"SELECT {_COPY_COLUMNS} FROM saved_cards_old")
            conn.execute("DROP TABLE saved_cards_old")
            conn.commit()


def _connect():
    global _initialized
    if USE_POSTGRES:
        conn = psycopg2.connect(DATABASE_URL, connect_timeout=10)
    else:
        conn = sqlite3.connect(SQLITE_PATH, timeout=10)
        conn.row_factory = sqlite3.Row
    if not _initialized:
        with _init_lock:
            if not _initialized:
                _execute(conn, _SCHEMA)
                _execute(conn, _HISTORY_SCHEMA)
                _execute(conn, _HISTORY_INDEX)
                _execute(conn, _STATE_SCHEMA)
                _execute(conn, _REVIEW_SCHEMA)
                conn.commit()
                _migrate_primary_key(conn)
                _initialized = True
    return conn


def _execute(conn, sql, params=()):
    """Run one statement; returns a cursor whose rows can be read as dicts."""
    if USE_POSTGRES:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(sql, params)
        return cur
    return conn.execute(sql, params)


def is_saved(username, product_id, printing=""):
    with closing(_connect()) as conn:
        row = _execute(
            conn,
            f"SELECT 1 FROM saved_cards WHERE username = {_PH} AND product_id = {_PH} "
            f"AND printing = {_PH}",
            (username, int(product_id), _norm_printing(printing))).fetchone()
    return row is not None


def add(username, card):
    """card: dict with product_id and optional name, set_name, number, rarity,
    set_id, market_price, printing, language. Saving the same card + printing
    twice keeps the original date."""
    with closing(_connect()) as conn:
        _execute(
            conn,
            f"""INSERT INTO saved_cards
                (username, product_id, name, set_name, number, rarity, set_id,
                 market_price, printing, language, saved_at)
                VALUES ({', '.join([_PH] * 11)})
                ON CONFLICT (username, product_id, printing) DO NOTHING""",
            (username, int(card["product_id"]), card.get("name") or "",
             card.get("set_name") or "", card.get("number") or "",
             card.get("rarity") or "", card.get("set_id"), card.get("market_price"),
             _norm_printing(card.get("printing")), card.get("language") or "en",
             datetime.now(timezone.utc).isoformat(timespec="seconds")))
        conn.commit()


def remove(username, product_id, printing=""):
    with closing(_connect()) as conn:
        _execute(conn,
                 f"DELETE FROM saved_cards WHERE username = {_PH} AND product_id = {_PH} "
                 f"AND printing = {_PH}",
                 (username, int(product_id), _norm_printing(printing)))
        conn.commit()


def list_cards(username):
    """Saved cards, newest first, as plain dicts."""
    with closing(_connect()) as conn:
        rows = _execute(
            conn,
            f"SELECT * FROM saved_cards WHERE username = {_PH} "
            "ORDER BY saved_at DESC, product_id DESC, printing",
            (username,)).fetchall()
    return [dict(r) for r in rows]


# --- price history ------------------------------------------------------------

def tracked_cards():
    """Every distinct (product, printing, language) saved by any account."""
    with closing(_connect()) as conn:
        rows = _execute(conn, "SELECT DISTINCT product_id, printing, language FROM saved_cards "
            "ORDER BY product_id, printing, language").fetchall()
    return [dict(r) for r in rows]


def record_prices(product_id, printing, language, checked_at, rows):
    """rows: [(condition, lowest_total, price, shipping), ...]; None values = no listing."""
    with closing(_connect()) as conn:
        for cond, total, price, shipping in rows:
            _execute(
                conn,
                f"""INSERT INTO price_history
                    (product_id, printing, language, checked_at, cond, lowest_total, price, shipping)
                    VALUES ({', '.join([_PH] * 8)})
                    ON CONFLICT (product_id, printing, language, checked_at, cond) DO NOTHING""",
                (int(product_id), _norm_printing(printing), language or "en",
                 checked_at, cond, total, price, shipping))
        conn.commit()


def latest_prices():
    """{(product_id, printing, language): {"checked_at": str, "conditions": {cond: usd_total or None}}}"""
    sql = """SELECT h.product_id, h.printing, h.language, h.checked_at, h.cond, h.lowest_total
             FROM price_history h
             JOIN (SELECT product_id, printing, language, MAX(checked_at) AS m
                   FROM price_history GROUP BY product_id, printing, language) l
               ON h.product_id = l.product_id AND h.printing = l.printing
              AND h.language = l.language AND h.checked_at = l.m"""
    out = {}
    with closing(_connect()) as conn:
        for r in _execute(conn, sql).fetchall():
            key = (r["product_id"], r["printing"], r["language"])
            entry = out.setdefault(key, {"checked_at": r["checked_at"], "conditions": {}})
            entry["conditions"][r["cond"]] = r["lowest_total"]
    return out


def low_prices(recent_days=30):
    """Lowest stored total (USD) per saved card and condition:
    {(product_id, printing, language): {cond: {"recent": x, "all": y}}}
    "recent" covers the last recent_days days; "all" is everything still in
    price_history (see prune_history). None = never had a listing in that window."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=recent_days)).isoformat(timespec="seconds")
    sql = f"""SELECT product_id, printing, language, cond,
                     MIN(lowest_total) AS low_all,
                     MIN(CASE WHEN checked_at >= {_PH} THEN lowest_total END) AS low_recent
              FROM price_history GROUP BY product_id, printing, language, cond"""
    out = {}
    with closing(_connect()) as conn:
        for r in _execute(conn, sql, (cutoff,)).fetchall():
            key = (r["product_id"], r["printing"], r["language"])
            out.setdefault(key, {})[r["cond"]] = {"recent": r["low_recent"], "all": r["low_all"]}
    return out


def price_series(product_id, printing, language):
    """Every stored check for one card/printing/language, oldest first:
    [(checked_at, cond, lowest_total_usd_or_None), ...]"""
    sql = (f"SELECT checked_at, cond, lowest_total FROM price_history "
           f"WHERE product_id = {_PH} AND printing = {_PH} AND language = {_PH} "
           f"ORDER BY checked_at")
    with closing(_connect()) as conn:
        rows = _execute(conn, sql, (int(product_id), _norm_printing(printing),
                                    language or "en")).fetchall()
    return [(r["checked_at"], r["cond"], r["lowest_total"]) for r in rows]


# --- eBay listing reviews -------------------------------------------------------

def get_reviews(product_id):
    """Every stored review for a product, as dicts (item_id, verdict, cond, snapshot, reviewed_at)."""
    with closing(_connect()) as conn:
        rows = _execute(
            conn,
            f"SELECT item_id, verdict, cond, snapshot, reviewed_at FROM ebay_listing_reviews "
            f"WHERE product_id = {_PH} ORDER BY reviewed_at",
            (int(product_id),)).fetchall()
    return [dict(r) for r in rows]


def get_review(product_id, item_id):
    with closing(_connect()) as conn:
        row = _execute(
            conn,
            f"SELECT item_id, verdict, cond FROM ebay_listing_reviews "
            f"WHERE product_id = {_PH} AND item_id = {_PH}",
            (int(product_id), item_id)).fetchone()
    return dict(row) if row else None


def set_review(product_id, item_id, verdict, cond="", snapshot="{}"):
    """Insert a review, or flip the verdict of an existing one (its stored
    condition and snapshot are kept)."""
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with closing(_connect()) as conn:
        _execute(
            conn,
            f"""INSERT INTO ebay_listing_reviews
                (product_id, item_id, verdict, cond, snapshot, reviewed_at)
                VALUES ({', '.join([_PH] * 6)})
                ON CONFLICT (product_id, item_id) DO UPDATE
                SET verdict = excluded.verdict, reviewed_at = excluded.reviewed_at""",
            (int(product_id), item_id, verdict, cond or "", snapshot or "{}", now))
        conn.commit()


def delete_reviews(product_id, item_ids):
    """Forget reviews whose listings have ended."""
    with closing(_connect()) as conn:
        for item_id in item_ids:
            _execute(conn,
                     f"DELETE FROM ebay_listing_reviews WHERE product_id = {_PH} AND item_id = {_PH}",
                     (int(product_id), item_id))
        conn.commit()


def claim_run(min_interval_seconds):
    """True for exactly one caller per interval, even across gunicorn workers."""
    now = datetime.now(timezone.utc)
    stamp = now.isoformat(timespec="seconds")
    cutoff = (now - timedelta(seconds=min_interval_seconds)).isoformat(timespec="seconds")
    with closing(_connect()) as conn:
        _execute(conn, f"INSERT INTO tracker_state (key, value) VALUES ('last_run', {_PH}) "
                       "ON CONFLICT (key) DO NOTHING", ("1970-01-01T00:00:00+00:00",))
        cur = _execute(conn, f"UPDATE tracker_state SET value = {_PH} "
                             f"WHERE key = 'last_run' AND value <= {_PH}", (stamp, cutoff))
        conn.commit()
        return cur.rowcount == 1


def prune_history(max_rows):
    """Keep at most max_rows; deletes the oldest check times first. 0 = keep everything."""
    if not max_rows:
        return 0
    with closing(_connect()) as conn:
        n = _execute(conn, "SELECT COUNT(*) AS n FROM price_history").fetchone()["n"]
        excess = n - int(max_rows)
        if excess <= 0:
            return 0
        cutoff = _execute(
            conn, f"SELECT checked_at FROM price_history ORDER BY checked_at LIMIT 1 OFFSET {int(excess) - 1}"
        ).fetchone()["checked_at"]
        _execute(conn, f"DELETE FROM price_history WHERE checked_at <= {_PH}", (cutoff,))
        conn.commit()
        return excess
