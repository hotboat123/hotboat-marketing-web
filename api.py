import os, threading
from datetime import datetime
from pathlib import Path
from typing import Optional

import pytz
from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from meta_pixel import (
    apply_meta_pixel_placeholder,
    get_meta_pixel_id,
    meta_pixel_startup_message,
)
from tiktok_pixel import (
    apply_tiktok_pixel_placeholder,
    get_tiktok_pixel_id,
    tiktok_pixel_startup_message,
)
from gtm import (
    apply_gtm_placeholders,
    get_gtm_container_id,
    gtm_startup_message,
)

_ROOT_DIR = Path(__file__).resolve().parent
_INDEX_PATH = _ROOT_DIR / "index.html"
_PACKS_PATH = _ROOT_DIR / "packs.html"
_META_PIXEL_ID = get_meta_pixel_id()
print(meta_pixel_startup_message(), flush=True)
_TIKTOK_PIXEL_ID = get_tiktok_pixel_id()
print(tiktok_pixel_startup_message(), flush=True)
_GTM_CONTAINER_ID = get_gtm_container_id()
print(gtm_startup_message(), flush=True)

CHILE_TZ     = pytz.timezone("America/Santiago")
DATABASE_URL = os.environ.get("DATABASE_URL", "")
USE_PG       = bool(DATABASE_URL)
_lock        = threading.Lock()

# ── App ───────────────────────────────────────────────────────────────────────
app = FastAPI(title="HotBoat Tracker")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type"],
)

# ── DB helpers ────────────────────────────────────────────────────────────────
if USE_PG:
    import psycopg2
    from psycopg2.extras import RealDictCursor

    def _get_conn():
        url = DATABASE_URL.replace("postgres://", "postgresql://", 1)
        return psycopg2.connect(url, cursor_factory=RealDictCursor)

    def _init_db():
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS booking_visitor_events (
                        id           SERIAL PRIMARY KEY,
                        session_id   VARCHAR(64)  NOT NULL,
                        visitor_id   VARCHAR(64),
                        event_type   VARCHAR(96)  NOT NULL,
                        extra_date   TEXT,
                        time_label   VARCHAR(16),
                        lang         VARCHAR(8)   DEFAULT 'es',
                        referrer     TEXT         DEFAULT '',
                        is_returning BOOLEAN      DEFAULT FALSE,
                        recorded_at  TIMESTAMPTZ  DEFAULT NOW()
                    )
                """)
                cur.execute("ALTER TABLE booking_visitor_events ADD COLUMN IF NOT EXISTS visitor_id VARCHAR(64)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_bve_sid ON booking_visitor_events(session_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_bve_vid ON booking_visitor_events(visitor_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS idx_bve_ts  ON booking_visitor_events(recorded_at)")
            conn.commit()

    def _insert(sid, event, extra, lang, referrer, returning, now, time_label, vid=None):
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """INSERT INTO booking_visitor_events
                       (session_id, visitor_id, event_type, extra_date, time_label, lang, referrer, is_returning, recorded_at)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (sid, vid, event, extra, time_label, lang, referrer, returning, now),
                )
            conn.commit()

    def _query(sql, params=()):
        with _get_conn() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                return cur.fetchall()

else:
    import sqlite3
    DB_PATH = os.path.join(os.path.dirname(__file__), "visitor_events.db")

    def _init_db():
        with sqlite3.connect(DB_PATH) as c:
            c.execute("""
                CREATE TABLE IF NOT EXISTS booking_visitor_events (
                    id           INTEGER PRIMARY KEY AUTOINCREMENT,
                    session_id   TEXT    NOT NULL,
                    visitor_id   TEXT,
                    event_type   TEXT    NOT NULL,
                    extra_date   TEXT,
                    time_label   TEXT,
                    lang         TEXT    DEFAULT 'es',
                    referrer     TEXT    DEFAULT '',
                    is_returning INTEGER DEFAULT 0,
                    recorded_at  TEXT    NOT NULL
                )
            """)
            existing_cols = {row[1] for row in c.execute("PRAGMA table_info(booking_visitor_events)")}
            if "visitor_id" not in existing_cols:
                c.execute("ALTER TABLE booking_visitor_events ADD COLUMN visitor_id TEXT")
            c.execute("CREATE INDEX IF NOT EXISTS idx_bve_sid ON booking_visitor_events(session_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_bve_vid ON booking_visitor_events(visitor_id)")
            c.execute("CREATE INDEX IF NOT EXISTS idx_bve_ts  ON booking_visitor_events(recorded_at)")
            c.commit()

    def _insert(sid, event, extra, lang, referrer, returning, now, time_label, vid=None):
        with sqlite3.connect(DB_PATH) as c:
            c.execute(
                """INSERT INTO booking_visitor_events
                   (session_id, visitor_id, event_type, extra_date, time_label, lang, referrer, is_returning, recorded_at)
                   VALUES (?,?,?,?,?,?,?,?,?)""",
                (sid, vid, event, extra, time_label, lang, referrer, int(returning), now),
            )
            c.commit()

    def _query(sql, params=()):
        with sqlite3.connect(DB_PATH) as c:
            return c.execute(sql, params).fetchall()

_init_db()
print(f"[DB] Using {'PostgreSQL' if USE_PG else 'SQLite (no DATABASE_URL found)'}", flush=True)

# ── Modelos ───────────────────────────────────────────────────────────────────
class TrackRequest(BaseModel):
    event:        str
    session_id:   str
    visitor_id:   Optional[str]  = None
    extra:        Optional[str]  = None
    lang:         Optional[str]  = "es"
    referrer:     Optional[str]  = ""
    is_returning: Optional[bool] = False

# ── Endpoints ─────────────────────────────────────────────────────────────────
@app.get("/api/debug-headers")
def debug_headers(request: Request):
    return dict(request.headers)


@app.post("/api/track")
def track(body: TrackRequest):
    sid   = (body.session_id or "").strip()[:64]
    event = (body.event      or "").strip()[:96]
    if not sid or not event:
        return {"ok": False}
    now        = datetime.now(CHILE_TZ)
    time_label = now.strftime("%H:%M")
    vid = (body.visitor_id or "").strip()[:64] or None
    try:
        with _lock:
            _insert(
                sid, event, body.extra,
                (body.lang     or "es")[:8],
                (body.referrer or "")[:200],
                body.is_returning,
                now.isoformat(),
                time_label,
                vid,
            )
    except Exception as e:
        print(f"[TRACK ERROR] {e}", flush=True)
        return {"ok": False, "error": str(e)}
    return {"ok": True}


@app.get("/api/stats")
def stats(days: int = 30):
    if USE_PG:
        f = f"recorded_at >= NOW() - INTERVAL '{days} days'"
    else:
        f = f"recorded_at >= datetime('now', '-{days} days')"

    def row(r): return list(r.values()) if isinstance(r, dict) else list(r)

    visits = row(_query(
        f"SELECT COUNT(DISTINCT session_id) FROM booking_visitor_events "
        f"WHERE event_type='page_visit' AND {f}"
    )[0])[0]

    funnel = _query(
        f"SELECT event_type, COUNT(*) AS hits, COUNT(DISTINCT session_id) AS sessions "
        f"FROM booking_visitor_events WHERE {f} "
        f"GROUP BY event_type ORDER BY hits DESC"
    )

    by_lang = _query(
        f"SELECT lang, COUNT(DISTINCT session_id) AS sessions "
        f"FROM booking_visitor_events WHERE event_type='page_visit' AND {f} "
        f"GROUP BY lang ORDER BY sessions DESC"
    )

    returning = _query(
        f"SELECT is_returning, COUNT(DISTINCT session_id) "
        f"FROM booking_visitor_events WHERE event_type='page_visit' AND {f} "
        f"GROUP BY is_returning"
    )

    return {
        "days":         days,
        "total_visits": visits,
        "funnel":       [{"event": row(r)[0], "hits": row(r)[1], "sessions": row(r)[2]} for r in funnel],
        "by_lang":      [{"lang": row(r)[0], "sessions": row(r)[1]} for r in by_lang],
        "returning":    {("returning" if row(r)[0] else "new"): row(r)[1] for r in returning},
    }


@app.get("/api/session/{sid}")
def session_detail(sid: str):
    ph = "%s" if USE_PG else "?"
    rows = _query(
        f"SELECT event_type, extra_date, time_label, lang, recorded_at "
        f"FROM booking_visitor_events WHERE session_id={ph} ORDER BY recorded_at ASC",
        (sid[:64],)
    )
    def row(r): return list(r.values()) if isinstance(r, dict) else list(r)
    return {"session_id": sid, "events": [
        {"event": row(r)[0], "extra": row(r)[1], "time": row(r)[2], "lang": row(r)[3], "at": str(row(r)[4])}
        for r in rows
    ]}


# ── Sirve la landing (pixel Meta / GTM inyectados si hay ID configurado) ─────
def _serve_index() -> HTMLResponse:
    raw = _INDEX_PATH.read_text(encoding="utf-8")
    body = apply_meta_pixel_placeholder(raw, _META_PIXEL_ID)
    body = apply_tiktok_pixel_placeholder(body, _TIKTOK_PIXEL_ID)
    body = apply_gtm_placeholders(body, _GTM_CONTAINER_ID)
    return HTMLResponse(content=body, media_type="text/html; charset=utf-8")


def _serve_packs() -> HTMLResponse:
    raw = _PACKS_PATH.read_text(encoding="utf-8")
    body = apply_meta_pixel_placeholder(raw, _META_PIXEL_ID)
    body = apply_tiktok_pixel_placeholder(body, _TIKTOK_PIXEL_ID)
    body = apply_gtm_placeholders(body, _GTM_CONTAINER_ID)
    return HTMLResponse(content=body, media_type="text/html; charset=utf-8")


@app.get("/")
def landing_root(request: Request):
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    if host.startswith("packs."):
        return _serve_packs()
    return _serve_index()


@app.get("/index.html")
def landing_index():
    return _serve_index()


@app.get("/packs")
@app.get("/packs/")
@app.get("/packs.html")
def landing_packs():
    return _serve_packs()


@app.get("/pr")
@app.get("/pr/")
def landing_pt_br():
    """Misma landing; el cliente fuerza idioma según pathname (/pr, /en, /fr)."""
    return _serve_index()


@app.get("/en")
@app.get("/en/")
def landing_en():
    return _serve_index()


@app.get("/fr")
@app.get("/fr/")
def landing_fr():
    return _serve_index()


# ── Static assets ─────────────────────────────────────────────────────────
# Deliberately NOT a catch-all mount at "/" — that used to serve the entire
# repo root (api.py, env.example, visitor_events.db included) as public
# files. Only the folders/files the site actually links to are exposed.
_PUBLIC_ROOT_FILES = {
    "LOGO_HOTBOAT.svg",
    "LOGO_HOTBOAT.xml",
    "logo_hotboat.jpg",
    "logo_hotboat_blanco.png",
    "tracker.js",
}


@app.get("/{filename}")
def public_root_file(filename: str):
    if filename not in _PUBLIC_ROOT_FILES:
        raise HTTPException(status_code=404)
    return FileResponse(_ROOT_DIR / filename)


app.mount("/images", StaticFiles(directory=_ROOT_DIR / "images"), name="images")
app.mount("/packs", StaticFiles(directory=_ROOT_DIR / "packs"), name="packs-assets")
app.mount("/privacidad", StaticFiles(directory=_ROOT_DIR / "privacidad", html=True), name="privacidad")
