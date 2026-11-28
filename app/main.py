"""FastAPI application for Unhoardarr."""
import csv
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import FileResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from .db import get_conn, get_runtime_settings, init_db, now_iso, save_runtime_settings
from .deleter import execute_queue_deletion, get_current_job, start_live_delete_job
from .scoring import DEFAULT_WEIGHTS, PRESETS, plan_target_reclaim, score_item
from .sync import run_full_sync, test_connection


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="Unhoardarr", version="1.0.0", lifespan=lifespan)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


def _hydrate_row(row: dict[str, Any], queued_uids: set[str], protected_map: dict[str, str]) -> dict[str, Any]:
    it = dict(row)
    it["genres"] = json.loads(it.pop("genres_json", "[]") or "[]")
    it["tags"] = json.loads(it.pop("tags_json", "[]") or "[]")
    it["size_gb"] = round((it.get("size_bytes") or 0) / (1024 ** 3), 2)
    it["queued"] = it["uid"] in queued_uids
    it["protected"] = it["uid"] in protected_map
    it["protected_reason"] = protected_map.get(it["uid"])
    return it


def _load_filtered_scored(
    media_type: str = "all",
    search: str = "",
    min_size_gb: float | None = None,
    max_rating: float | None = None,
    max_votes: int | None = None,
    min_days_in_lib: int | None = None,
    max_year: int | None = None,
    min_year: int | None = None,
    watch_filter: str = "all",       # all | never | stale_365 | stale_180 | watched
    resolution: str = "",            # csv of 2160,1080,720,sd (include)
    exclude_resolution: str = "",    # csv of 2160,1080,720,sd (exclude)
    genre: str = "",                 # csv of genres (include any)
    exclude_genre: str = "",         # csv of genres (exclude any)
    tag: str = "",                   # csv of tags (include any)
    exclude_tag: str = "",           # csv of tags (exclude any)
    series_status: str = "all",      # all | ended | continuing
    hide_protected: bool = True,
    only_queued: bool = False,
    weights: dict[str, float] | None = None,
) -> tuple[list[dict[str, Any]], bool]:
    with get_conn() as conn:
        rows = conn.execute("SELECT * FROM media_items").fetchall()
        queued_uids = {r["uid"] for r in conn.execute("SELECT uid FROM queue_items").fetchall()}
        protected_map = {
            r["uid"]: r["reason"] for r in conn.execute("SELECT uid, reason FROM protected_items").fetchall()
        }

    has_watch = any(r["watch_source"] is not None for r in rows)
    q = (search or "").strip().lower()
    g_inc = {x.strip().lower() for x in (genre or "").split(",") if x.strip()}
    g_exc = {x.strip().lower() for x in (exclude_genre or "").split(",") if x.strip()}
    t_inc = {x.strip().lower() for x in (tag or "").split(",") if x.strip()}
    t_exc = {x.strip().lower() for x in (exclude_tag or "").split(",") if x.strip()}
    r_inc = {x.strip().lower() for x in (resolution or "").split(",") if x.strip() and x.strip().lower() != "all"}
    r_exc = {x.strip().lower() for x in (exclude_resolution or "").split(",") if x.strip() and x.strip().lower() != "all"}

    def _res_bucket(res_val: int | None) -> str:
        r = res_val or 0
        if r >= 2160:
            return "2160"
        if r == 1080:
            return "1080"
        if r == 720:
            return "720"
        if r > 0:
            return "sd"
        return "unknown"

    out: list[dict[str, Any]] = []
    for raw in rows:
        it = _hydrate_row(dict(raw), queued_uids, protected_map)

        if media_type != "all" and it["media_type"] != media_type:
            continue
        if hide_protected and it["protected"]:
            continue
        if only_queued and not it["queued"]:
            continue
        if min_size_gb is not None and it["size_gb"] < min_size_gb:
            continue
        eff_rating = it.get("imdb_rating") or it.get("tmdb_rating")
        if max_rating is not None and eff_rating is not None and eff_rating > max_rating:
            continue
        eff_votes = it.get("imdb_votes") or it.get("tmdb_votes") or 0
        if max_votes is not None and eff_votes > max_votes:
            continue
        if min_days_in_lib is not None and (it.get("days_in_library") or 0) < min_days_in_lib:
            continue
        if max_year is not None and (it.get("year") or 9999) > max_year:
            continue
        if min_year is not None and (it.get("year") or 0) < min_year:
            continue

        if watch_filter == "never" and (it.get("play_count") or 0) > 0:
            continue
        elif watch_filter == "stale_365":
            if (it.get("play_count") or 0) > 0 and (it.get("days_since_watched") or 0) < 365:
                continue
        elif watch_filter == "stale_180":
            if (it.get("play_count") or 0) > 0 and (it.get("days_since_watched") or 0) < 180:
                continue
        elif watch_filter == "watched" and (it.get("play_count") or 0) == 0:
            continue

        rb = _res_bucket(it.get("resolution"))
        if r_inc and rb not in r_inc:
            continue
        if r_exc and rb in r_exc:
            continue

        if series_status != "all" and it["media_type"] == "series":
            if (it.get("series_status") or "").lower() != series_status:
                continue

        genres_l = [g.lower() for g in it["genres"]]
        tags_l = [t.lower() for t in it["tags"]]
        if g_inc and not any(g in g_inc for g in genres_l):
            continue
        if g_exc and any(g in g_exc for g in genres_l):
            continue
        if t_inc and not any(t in t_inc for t in tags_l):
            continue
        if t_exc and any(t in t_exc for t in tags_l):
            continue

        if q:
            hay = f"{it['title']} {it.get('year') or ''} {' '.join(genres_l)} {' '.join(tags_l)} {it.get('path') or ''}".lower()
            if q not in hay:
                continue

        sc = score_item(it, weights=weights, has_watch_data=has_watch)
        it["prune_score"] = sc["score"]
        it["score_breakdown"] = sc["breakdown"]
        out.append(it)

    return out, has_watch


@app.get("/")
async def index():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/api/stats")
async def api_stats():
    with get_conn() as conn:
        tot = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(size_bytes),0) AS sz, "
            "SUM(CASE WHEN media_type='movie' THEN 1 ELSE 0 END) AS movies, "
            "COALESCE(SUM(CASE WHEN media_type='movie' THEN size_bytes ELSE 0 END),0) AS movies_sz, "
            "SUM(CASE WHEN media_type='series' THEN 1 ELSE 0 END) AS series, "
            "COALESCE(SUM(CASE WHEN media_type='series' THEN size_bytes ELSE 0 END),0) AS series_sz, "
            "SUM(CASE WHEN watch_source IS NOT NULL THEN 1 ELSE 0 END) AS watch_connected "
            "FROM media_items"
        ).fetchone()
        q = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(m.size_bytes),0) AS sz "
            "FROM queue_items q JOIN media_items m ON m.uid = q.uid"
        ).fetchone()
        prot_cnt = conn.execute("SELECT COUNT(*) AS cnt FROM protected_items").fetchone()["cnt"]
        last_sync = conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT 1").fetchone()

        # Distinct genres & tags for filter dropdowns
        genres_set: set[str] = set()
        tags_set: set[str] = set()
        for r in conn.execute("SELECT genres_json, tags_json FROM media_items").fetchall():
            for g in json.loads(r["genres_json"] or "[]"):
                genres_set.add(g)
            for t in json.loads(r["tags_json"] or "[]"):
                tags_set.add(t)

    cfg = get_runtime_settings()
    return {
        "total_items": tot["cnt"],
        "total_gb": round(tot["sz"] / (1024 ** 3), 2),
        "total_tb": round(tot["sz"] / (1024 ** 4), 2),
        "movies_count": tot["movies"] or 0,
        "movies_tb": round(tot["movies_sz"] / (1024 ** 4), 2),
        "series_count": tot["series"] or 0,
        "series_tb": round(tot["series_sz"] / (1024 ** 4), 2),
        "watch_connected": (tot["watch_connected"] or 0) > 0,
        "queue_count": q["cnt"],
        "queue_gb": round(q["sz"] / (1024 ** 3), 2),
        "protected_count": prot_cnt,
        "last_sync": dict(last_sync) if last_sync else None,
        "genres": sorted(genres_set),
        "tags": sorted(tags_set),
        "presets": PRESETS,
        "default_weights": DEFAULT_WEIGHTS,
        "dry_run_default": bool(cfg.get("dry_run_default", True)),
    }


@app.get("/api/media")
async def api_media(
    media_type: str = "all",
    search: str = "",
    min_size_gb: float | None = None,
    max_rating: float | None = None,
    max_votes: int | None = None,
    min_days_in_lib: int | None = None,
    max_year: int | None = None,
    min_year: int | None = None,
    watch_filter: str = "all",
    resolution: str = "",
    exclude_resolution: str = "",
    genre: str = "",
    exclude_genre: str = "",
    tag: str = "",
    exclude_tag: str = "",
    series_status: str = "all",
    hide_protected: bool = True,
    only_queued: bool = False,
    sort_by: str = "prune_score",
    sort_dir: str = "desc",
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=10, le=250),
    w_watch: float | None = None,
    w_obscurity: float | None = None,
    w_rating: float | None = None,
    w_age: float | None = None,
    w_size: float | None = None,
):
    weights = {
        k: v
        for k, v in {
            "watch": w_watch,
            "obscurity": w_obscurity,
            "rating": w_rating,
            "age": w_age,
            "size": w_size,
        }.items()
        if v is not None
    }
    items, has_watch = _load_filtered_scored(
        media_type=media_type,
        search=search,
        min_size_gb=min_size_gb,
        max_rating=max_rating,
        max_votes=max_votes,
        min_days_in_lib=min_days_in_lib,
        max_year=max_year,
        min_year=min_year,
        watch_filter=watch_filter,
        resolution=resolution,
        exclude_resolution=exclude_resolution,
        genre=genre,
        exclude_genre=exclude_genre,
        tag=tag,
        exclude_tag=exclude_tag,
        series_status=series_status,
        hide_protected=hide_protected,
        only_queued=only_queued,
        weights=weights or None,
    )

    reverse = sort_dir.lower() != "asc"
    sort_keys = {
        "prune_score": lambda x: (x["prune_score"], x["size_bytes"]),
        "size_bytes": lambda x: (x["size_bytes"], x["prune_score"]),
        "imdb_rating": lambda x: (x.get("imdb_rating") or x.get("tmdb_rating") or 0.0, x["size_bytes"]),
        "imdb_votes": lambda x: (x.get("imdb_votes") or x.get("tmdb_votes") or 0, x["size_bytes"]),
        "popularity": lambda x: (x.get("popularity") or 0.0, x["size_bytes"]),
        "year": lambda x: (x.get("year") or 0, x["sort_title"]),
        "days_in_library": lambda x: (x.get("days_in_library") or 0, x["size_bytes"]),
        "play_count": lambda x: (x.get("play_count") or 0, x["size_bytes"]),
        "title": lambda x: x["sort_title"],
        "gb_per_hour": lambda x: (x.get("gb_per_hour") or 0.0, x["size_bytes"]),
    }
    items.sort(key=sort_keys.get(sort_by, sort_keys["prune_score"]), reverse=reverse)

    total_count = len(items)
    total_bytes = sum(x["size_bytes"] for x in items)
    start = (page - 1) * page_size
    page_items = items[start : start + page_size]

    return {
        "total_count": total_count,
        "total_gb": round(total_bytes / (1024 ** 3), 2),
        "total_tb": round(total_bytes / (1024 ** 4), 2),
        "page": page,
        "page_size": page_size,
        "pages": max(1, (total_count + page_size - 1) // page_size),
        "watch_connected": has_watch,
        "items": page_items,
    }


class PlanRequest(BaseModel):
    target_gb: float
    strategy: str = "score"  # score | size | balanced
    stage_immediately: bool = False
    replace_queue: bool = False
    filters: dict[str, Any] = {}
    weights: dict[str, float] = {}


@app.post("/api/plan")
async def api_plan(req: PlanRequest):
    f = req.filters or {}
    items, _ = _load_filtered_scored(
        media_type=f.get("media_type", "all"),
        search=f.get("search", ""),
        min_size_gb=f.get("min_size_gb"),
        max_rating=f.get("max_rating"),
        max_votes=f.get("max_votes"),
        min_days_in_lib=f.get("min_days_in_lib"),
        max_year=f.get("max_year"),
        min_year=f.get("min_year"),
        watch_filter=f.get("watch_filter", "all"),
        resolution=f.get("resolution", ""),
        exclude_resolution=f.get("exclude_resolution", ""),
        genre=f.get("genre", ""),
        exclude_genre=f.get("exclude_genre", ""),
        tag=f.get("tag", ""),
        exclude_tag=f.get("exclude_tag", ""),
        series_status=f.get("series_status", "all"),
        hide_protected=True,
        weights=req.weights or None,
    )
    plan = plan_target_reclaim(items, target_gb=req.target_gb, strategy=req.strategy)

    if req.stage_immediately:
        ts = now_iso()
        with get_conn() as conn:
            if req.replace_queue:
                conn.execute("DELETE FROM queue_items")
            conn.executemany(
                "INSERT OR IGNORE INTO queue_items(uid, added_at, note) VALUES (?, ?, ?)",
                [(u, ts, f"Goal plan ({req.target_gb} GB, {req.strategy})") for u in plan["uids"]],
            )
    return plan


class QueueModifyRequest(BaseModel):
    uids: list[str]
    note: str = ""


@app.get("/api/queue")
async def api_queue_list():
    with get_conn() as conn:
        rows = conn.execute(
            "SELECT m.*, q.added_at AS queued_at, q.note AS queue_note "
            "FROM queue_items q JOIN media_items m ON m.uid = q.uid "
            "ORDER BY m.size_bytes DESC"
        ).fetchall()
        prot = {r["uid"]: r["reason"] for r in conn.execute("SELECT uid, reason FROM protected_items").fetchall()}
    queued_uids = {r["uid"] for r in rows}
    items = [_hydrate_row(dict(r), queued_uids, prot) for r in rows]
    total_bytes = sum(x["size_bytes"] for x in items)
    return {
        "count": len(items),
        "total_gb": round(total_bytes / (1024 ** 3), 2),
        "total_tb": round(total_bytes / (1024 ** 4), 2),
        "items": items,
    }


@app.post("/api/queue/add")
async def api_queue_add(req: QueueModifyRequest):
    ts = now_iso()
    with get_conn() as conn:
        conn.executemany(
            "INSERT OR IGNORE INTO queue_items(uid, added_at, note) VALUES (?, ?, ?)",
            [(u, ts, req.note) for u in req.uids],
        )
    return {"ok": True, "added": len(req.uids)}


@app.post("/api/queue/remove")
async def api_queue_remove(req: QueueModifyRequest):
    with get_conn() as conn:
        conn.executemany("DELETE FROM queue_items WHERE uid=?", [(u,) for u in req.uids])
    return {"ok": True, "removed": len(req.uids)}


@app.post("/api/queue/clear")
async def api_queue_clear():
    with get_conn() as conn:
        conn.execute("DELETE FROM queue_items")
    return {"ok": True}


@app.get("/api/queue/export")
async def api_queue_export(fmt: str = "csv"):
    data = await api_queue_list()
    if fmt == "json":
        return data
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["type", "title", "year", "size_gb", "quality", "imdb_rating", "imdb_votes", "play_count", "imdb_id", "tmdb_id", "path"])
    for it in data["items"]:
        w.writerow([
            it["media_type"], it["title"], it.get("year") or "", it["size_gb"],
            it.get("quality") or "", it.get("imdb_rating") or "", it.get("imdb_votes") or "",
            it.get("play_count") or 0, it.get("imdb_id") or "", it.get("tmdb_id") or "",
            it.get("path") or "",
        ])
    buf.seek(0)
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv",
        headers={"Content-Disposition": "attachment; filename=unhoardarr-queue.csv"},
    )


class ExecuteDeleteRequest(BaseModel):
    uids: list[str] | None = None
    delete_files: bool = True
    add_exclusion: bool = True
    dry_run: bool = True
    confirm_text: str = ""


@app.get("/api/queue/job")
async def api_queue_job():
    return get_current_job()


@app.post("/api/queue/execute")
async def api_queue_execute(req: ExecuteDeleteRequest):
    if not req.dry_run and req.confirm_text.strip() != "DELETE":
        raise HTTPException(status_code=400, detail="Type DELETE to confirm live deletion.")
    uids = req.uids
    if not uids:
        with get_conn() as conn:
            uids = [r["uid"] for r in conn.execute("SELECT uid FROM queue_items").fetchall()]
    if not uids:
        return {"ok": False, "message": "Queue is empty"}
    if req.dry_run:
        return await execute_queue_deletion(
            uids=uids,
            delete_files=req.delete_files,
            add_exclusion=req.add_exclusion,
            dry_run=True,
        )
    return start_live_delete_job(
        uids=uids,
        delete_files=req.delete_files,
        add_exclusion=req.add_exclusion,
        post_sync_coro=run_full_sync,
    )


class ProtectRequest(BaseModel):
    uid: str
    protect: bool = True
    reason: str = "Pinned by user"


@app.post("/api/protect")
async def api_protect(req: ProtectRequest):
    with get_conn() as conn:
        if req.protect:
            conn.execute(
                "INSERT OR REPLACE INTO protected_items(uid, reason, created_at) VALUES (?, ?, ?)",
                (req.uid, req.reason, now_iso()),
            )
            conn.execute("DELETE FROM queue_items WHERE uid=?", (req.uid,))
        else:
            conn.execute("DELETE FROM protected_items WHERE uid=?", (req.uid,))
    return {"ok": True}


@app.get("/api/audit")
async def api_audit(limit: int = Query(200, ge=1, le=1000)):
    with get_conn() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        ]
    for r in rows:
        r["size_gb"] = round((r.get("size_bytes") or 0) / (1024 ** 3), 2)
    return {"items": rows}


@app.post("/api/sync")
async def api_sync():
    return await run_full_sync()


@app.get("/api/settings")
async def api_get_settings():
    cfg = get_runtime_settings()
    return {
        "radarr_url": cfg.get("radarr_url", ""),
        "radarr_configured": bool(cfg.get("radarr_url") and cfg.get("radarr_api_key")),
        "sonarr_url": cfg.get("sonarr_url", ""),
        "sonarr_configured": bool(cfg.get("sonarr_url") and cfg.get("sonarr_api_key")),
        "tautulli_url": cfg.get("tautulli_url", ""),
        "tautulli_configured": bool(cfg.get("tautulli_url") and cfg.get("tautulli_api_key")),
        "plex_url": cfg.get("plex_url", ""),
        "plex_configured": bool(cfg.get("plex_url") and cfg.get("plex_token")),
        "dry_run_default": bool(cfg.get("dry_run_default", True)),
    }


class SettingsUpdate(BaseModel):
    radarr_url: str | None = None
    radarr_api_key: str | None = None
    sonarr_url: str | None = None
    sonarr_api_key: str | None = None
    tautulli_url: str | None = None
    tautulli_api_key: str | None = None
    plex_url: str | None = None
    plex_token: str | None = None
    dry_run_default: bool | None = None


@app.post("/api/settings")
async def api_save_settings(req: SettingsUpdate):
    updates = {}
    for k, v in req.model_dump().items():
        if v is None:
            continue
        # Don't overwrite existing secret with blank string
        if k in ("radarr_api_key", "sonarr_api_key", "tautulli_api_key", "plex_token") and v == "":
            continue
        updates[k] = v
    save_runtime_settings(updates)
    return await api_get_settings()


class TestConnRequest(BaseModel):
    service: str
    url: str | None = None
    key: str | None = None


@app.post("/api/settings/test")
async def api_test_settings(req: TestConnRequest):
    cfg = get_runtime_settings()
    key_field = "plex_token" if req.service == "plex" else f"{req.service}_api_key"
    url = req.url or cfg.get(f"{req.service}_url", "")
    key = req.key or cfg.get(key_field, "")
    return await test_connection(req.service, url, key)
