"""Safe deletion execution via Radarr/Sonarr v3 API with dry-run, live progress & audit log."""
import asyncio
import uuid
from typing import Any, Awaitable, Callable
import httpx
from .db import get_conn, get_runtime_settings, now_iso

# In-memory tracker for the active/last live deletion job
CURRENT_JOB: dict[str, Any] = {"status": "idle"}


def get_current_job() -> dict[str, Any]:
    return dict(CURRENT_JOB)


def _flush_db(audit_rows: list[tuple[Any, ...]], deleted_uids: list[tuple[str]]) -> None:
    if not audit_rows and not deleted_uids:
        return
    with get_conn() as conn:
        if audit_rows:
            conn.executemany(
                "INSERT INTO audit_log(uid, media_type, title, year, imdb_id, tmdb_id, size_bytes, action, delete_files, add_exclusion, detail, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                audit_rows,
            )
        if deleted_uids:
            conn.executemany("DELETE FROM queue_items WHERE uid=?", deleted_uids)
            conn.executemany("DELETE FROM media_items WHERE uid=?", deleted_uids)


async def execute_queue_deletion(
    uids: list[str],
    delete_files: bool = True,
    add_exclusion: bool = True,
    dry_run: bool = True,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Delete (or dry-run delete) selected items via Radarr/Sonarr API and log every action."""
    cfg = get_runtime_settings()
    if not uids:
        return {"ok": False, "message": "No items selected", "results": []}

    with get_conn() as conn:
        placeholders = ",".join(["?"] * len(uids))
        rows = [
            dict(r)
            for r in conn.execute(
                f"SELECT * FROM media_items WHERE uid IN ({placeholders})", uids
            ).fetchall()
        ]
        prot = {
            r["uid"]
            for r in conn.execute(
                f"SELECT uid FROM protected_items WHERE uid IN ({placeholders})", uids
            ).fetchall()
        }

    results: list[dict[str, Any]] = []
    audit_batch: list[tuple[Any, ...]] = []
    deleted_batch: list[tuple[str]] = []
    freed_bytes = 0
    errors_count = 0
    deleted_count = 0
    processed = 0
    total = len(rows)

    async with httpx.AsyncClient(timeout=30.0, verify=False) as client:
        for item in rows:
            uid = item["uid"]
            processed += 1
            ts = now_iso()

            if uid in prot:
                entry = {
                    "uid": uid,
                    "title": item["title"],
                    "year": item.get("year"),
                    "size_gb": round(item["size_bytes"] / (1024 ** 3), 2),
                    "status": "skipped",
                    "detail": "Item is protected/pinned",
                }
                if len(results) < 250:
                    results.append(entry)
                if progress_cb:
                    progress_cb({
                        "processed": processed, "total": total,
                        "deleted_count": deleted_count, "errors_count": errors_count,
                        "freed_gb": round(freed_bytes / (1024 ** 3), 2),
                        "current_title": f"{item['title']} ({item.get('year') or '?'})",
                        "entry": entry,
                    })
                continue

            is_movie = item["media_type"] == "movie"
            base_url = cfg.get("radarr_url") if is_movie else cfg.get("sonarr_url")
            api_key = cfg.get("radarr_api_key") if is_movie else cfg.get("sonarr_api_key")

            if is_movie:
                endpoint = (
                    f"{base_url}/api/v3/movie/{item['arr_id']}"
                    f"?deleteFiles={'true' if delete_files else 'false'}"
                    f"&addImportExclusion={'true' if add_exclusion else 'false'}"
                )
            else:
                endpoint = (
                    f"{base_url}/api/v3/series/{item['arr_id']}"
                    f"?deleteFiles={'true' if delete_files else 'false'}"
                    f"&addImportListExclusion={'true' if add_exclusion else 'false'}"
                )

            if dry_run:
                action = "dry_run"
                detail = f"DRY RUN: DELETE {endpoint}"
                status = "dry_run"
                freed_bytes += item["size_bytes"]
                deleted_count += 1
            else:
                if not base_url or not api_key:
                    action = "error"
                    detail = f"Missing URL or API key for {'Radarr' if is_movie else 'Sonarr'}"
                    status = "error"
                    errors_count += 1
                else:
                    try:
                        r = await client.delete(endpoint, headers={"X-Api-Key": api_key})
                        r.raise_for_status()
                        action = "deleted"
                        detail = f"Deleted via {'Radarr' if is_movie else 'Sonarr'} API"
                        status = "deleted"
                        freed_bytes += item["size_bytes"]
                        deleted_count += 1
                        deleted_batch.append((uid,))
                    except Exception as e:
                        action = "error"
                        detail = str(e)
                        status = "error"
                        errors_count += 1

            audit_batch.append((
                uid,
                item["media_type"],
                item["title"],
                item.get("year"),
                item.get("imdb_id"),
                item.get("tmdb_id"),
                item["size_bytes"],
                action,
                1 if delete_files else 0,
                1 if add_exclusion else 0,
                detail,
                ts,
            ))

            entry = {
                "uid": uid,
                "title": item["title"],
                "year": item.get("year"),
                "size_gb": round(item["size_bytes"] / (1024 ** 3), 2),
                "status": status,
                "detail": detail,
            }
            if len(results) < 250:
                results.append(entry)

            # Flush every 10 items on live runs so DB stays current if page reloads
            if not dry_run and len(audit_batch) >= 10:
                _flush_db(audit_batch, deleted_batch)
                audit_batch.clear()
                deleted_batch.clear()

            if progress_cb:
                progress_cb({
                    "processed": processed, "total": total,
                    "deleted_count": deleted_count, "errors_count": errors_count,
                    "freed_gb": round(freed_bytes / (1024 ** 3), 2),
                    "current_title": f"{item['title']} ({item.get('year') or '?'})",
                    "entry": entry,
                })

    _flush_db(audit_batch, deleted_batch)

    return {
        "ok": True,
        "dry_run": dry_run,
        "count": processed,
        "deleted_count": deleted_count,
        "errors_count": errors_count,
        "freed_gb": round(freed_bytes / (1024 ** 3), 2),
        "truncated": processed > len(results),
        "results": results,
    }


def start_live_delete_job(
    uids: list[str],
    delete_files: bool,
    add_exclusion: bool,
    post_sync_coro: Callable[[], Awaitable[dict[str, Any]]],
) -> dict[str, Any]:
    """Start a background live deletion job and track live progress in CURRENT_JOB."""
    global CURRENT_JOB
    if CURRENT_JOB.get("status") in ("running", "syncing"):
        return {"ok": False, "message": "A deletion job is already running", "job": dict(CURRENT_JOB)}

    job_id = str(uuid.uuid4())[:8]
    CURRENT_JOB = {
        "ok": True,
        "job_id": job_id,
        "status": "running",
        "dry_run": False,
        "total": len(uids),
        "processed": 0,
        "deleted_count": 0,
        "errors_count": 0,
        "freed_gb": 0.0,
        "current_title": "Starting...",
        "recent": [],
        "sync": None,
        "started_at": now_iso(),
        "finished_at": None,
        "error": None,
    }

    def on_progress(p: dict[str, Any]) -> None:
        CURRENT_JOB["processed"] = p["processed"]
        CURRENT_JOB["total"] = p["total"]
        CURRENT_JOB["deleted_count"] = p["deleted_count"]
        CURRENT_JOB["errors_count"] = p["errors_count"]
        CURRENT_JOB["freed_gb"] = p["freed_gb"]
        CURRENT_JOB["current_title"] = p["current_title"]
        recent = CURRENT_JOB["recent"]
        recent.insert(0, p["entry"])
        if len(recent) > 40:
            del recent[40:]

    async def _runner() -> None:
        try:
            await execute_queue_deletion(
                uids=uids,
                delete_files=delete_files,
                add_exclusion=add_exclusion,
                dry_run=False,
                progress_cb=on_progress,
            )
            CURRENT_JOB["status"] = "syncing"
            CURRENT_JOB["current_title"] = "Re-syncing library from Radarr/Sonarr..."
            CURRENT_JOB["sync"] = await post_sync_coro()
            CURRENT_JOB["status"] = "done"
            CURRENT_JOB["finished_at"] = now_iso()
        except Exception as e:
            CURRENT_JOB["status"] = "error"
            CURRENT_JOB["error"] = str(e)
            CURRENT_JOB["finished_at"] = now_iso()

    asyncio.create_task(_runner())
    return {"ok": True, "async": True, "job": dict(CURRENT_JOB)}
