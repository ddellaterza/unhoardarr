"""SQLite persistence layer for Unhoardarr."""
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any
from .config import DB_PATH, ENV_DEFAULTS

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS media_items (
    uid TEXT PRIMARY KEY,               -- e.g. 'movie:123' or 'series:45'
    media_type TEXT NOT NULL,           -- 'movie' or 'series'
    arr_id INTEGER NOT NULL,
    title TEXT NOT NULL,
    sort_title TEXT NOT NULL,
    year INTEGER,
    added_at TEXT,
    days_in_library INTEGER,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    runtime_min INTEGER,
    gb_per_hour REAL,
    quality TEXT,
    resolution INTEGER,
    video_codec TEXT,
    episode_file_count INTEGER,
    episode_count INTEGER,
    season_count INTEGER,
    series_status TEXT,
    series_type TEXT,
    imdb_id TEXT,
    tmdb_id INTEGER,
    tvdb_id INTEGER,
    imdb_rating REAL,
    imdb_votes INTEGER,
    tmdb_rating REAL,
    tmdb_votes INTEGER,
    rt_score REAL,
    popularity REAL,
    genres_json TEXT DEFAULT '[]',
    tags_json TEXT DEFAULT '[]',
    collection_name TEXT,
    monitored INTEGER DEFAULT 1,
    path TEXT,
    root_folder TEXT,
    original_language TEXT,
    poster_url TEXT,
    -- Watch history (merged from Tautulli / Plex)
    play_count INTEGER DEFAULT 0,
    unique_viewers INTEGER DEFAULT 0,
    last_watched_at TEXT,
    days_since_watched INTEGER,
    watch_source TEXT,
    plex_rating_key TEXT,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_media_type ON media_items(media_type);
CREATE INDEX IF NOT EXISTS idx_size_bytes ON media_items(size_bytes DESC);
CREATE INDEX IF NOT EXISTS idx_play_count ON media_items(play_count);

CREATE TABLE IF NOT EXISTS queue_items (
    uid TEXT PRIMARY KEY,
    added_at TEXT NOT NULL,
    note TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS protected_items (
    uid TEXT PRIMARY KEY,
    reason TEXT DEFAULT 'Pinned by user',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uid TEXT NOT NULL,
    media_type TEXT NOT NULL,
    title TEXT NOT NULL,
    year INTEGER,
    imdb_id TEXT,
    tmdb_id INTEGER,
    size_bytes INTEGER NOT NULL DEFAULT 0,
    action TEXT NOT NULL,               -- 'dry_run' | 'deleted' | 'error'
    delete_files INTEGER DEFAULT 1,
    add_exclusion INTEGER DEFAULT 0,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL,
    movies_count INTEGER DEFAULT 0,
    series_count INTEGER DEFAULT 0,
    watch_matched INTEGER DEFAULT 0,
    detail TEXT
);
"""


def init_db() -> None:
    with get_conn() as conn:
        conn.executescript(SCHEMA_SQL)


@contextmanager
def get_conn():
    conn = sqlite3.connect(str(DB_PATH), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_runtime_settings() -> dict[str, Any]:
    """Return merged settings (SQLite overrides env defaults)."""
    merged = dict(ENV_DEFAULTS)
    with get_conn() as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
        for r in rows:
            try:
                merged[r["key"]] = json.loads(r["value"])
            except Exception:
                merged[r["key"]] = r["value"]
    return merged


def save_runtime_settings(updates: dict[str, Any]) -> dict[str, Any]:
    with get_conn() as conn:
        for k, v in updates.items():
            if v is None:
                continue
            if isinstance(v, str) and k.endswith("_url"):
                v = v.rstrip("/")
            conn.execute(
                "INSERT INTO settings(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (k, json.dumps(v)),
            )
    return get_runtime_settings()
