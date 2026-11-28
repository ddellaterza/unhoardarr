"""Async library sync engine for Radarr, Sonarr, Tautulli, and Plex."""
import json
import re
from datetime import datetime, timezone
from typing import Any
import httpx
from .db import get_conn, get_runtime_settings, now_iso


def _parse_iso_days_ago(iso_str: str | None) -> int | None:
    if not iso_str:
        return None
    try:
        s = iso_str.replace("Z", "+00:00")
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return max(0, int((datetime.now(timezone.utc) - dt).total_seconds() // 86400))
    except Exception:
        return None


def _norm_title(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _extract_poster(images: list[dict[str, Any]] | None) -> str | None:
    if not images:
        return None
    for img in images:
        if img.get("coverType") == "poster" and img.get("remoteUrl"):
            return img["remoteUrl"]
    return None


def _parse_resolution(quality_name: str | None, media_info: dict[str, Any] | None) -> int | None:
    if media_info:
        res = media_info.get("resolution") or ""
        m = re.search(r"(\d+)x(\d+)", str(res))
        if m:
            w, h = int(m.group(1)), int(m.group(2))
            if w >= 3800 or h >= 2000:
                return 2160
            if w >= 1800 or h >= 1000:
                return 1080
            if w >= 1200 or h >= 700:
                return 720
            return 480
    if quality_name:
        for r in (2160, 1080, 720, 576, 480):
            if str(r) in quality_name:
                return r
    return None


async def test_connection(service: str, url: str, key: str) -> dict[str, Any]:
    url = (url or "").rstrip("/")
    if not url or not key:
        return {"ok": False, "message": "URL and API key/token are required"}
    try:
        async with httpx.AsyncClient(timeout=15.0, verify=False) as client:
            if service in ("radarr", "sonarr"):
                r = await client.get(f"{url}/api/v3/system/status", headers={"X-Api-Key": key})
                r.raise_for_status()
                data = r.json()
                return {"ok": True, "message": f"Connected ({data.get('appName', service)} v{data.get('version', '?')})"}
            elif service == "tautulli":
                r = await client.get(f"{url}/api/v2", params={"apikey": key, "cmd": "get_tautulli_info"})
                r.raise_for_status()
                data = r.json().get("response", {})
                if data.get("result") != "success":
                    return {"ok": False, "message": data.get("message", "Tautulli auth failed")}
                ver = data.get("data", {}).get("tautulli_version", "?")
                return {"ok": True, "message": f"Connected (Tautulli v{ver})"}
            elif service == "plex":
                r = await client.get(
                    f"{url}/",
                    headers={"X-Plex-Token": key, "Accept": "application/json"},
                )
                r.raise_for_status()
                mc = r.json().get("MediaContainer", {})
                return {"ok": True, "message": f"Connected ({mc.get('friendlyName', 'Plex')} v{mc.get('version', '?')})"}
            return {"ok": False, "message": f"Unknown service: {service}"}
    except Exception as e:
        return {"ok": False, "message": str(e)}


async def _fetch_radarr(client: httpx.AsyncClient, url: str, key: str) -> list[dict[str, Any]]:
    headers = {"X-Api-Key": key}
    tags_r = await client.get(f"{url}/api/v3/tag", headers=headers)
    tags_r.raise_for_status()
    tag_map = {t["id"]: t["label"] for t in tags_r.json()}

    movies_r = await client.get(f"{url}/api/v3/movie", headers=headers)
    movies_r.raise_for_status()
    movies = movies_r.json()

    ts = now_iso()
    rows = []
    for m in movies:
        if not m.get("hasFile") and (m.get("sizeOnDisk") or 0) == 0:
            continue
        mf = m.get("movieFile") or {}
        size_bytes = m.get("sizeOnDisk") or mf.get("size") or 0
        runtime = m.get("runtime") or 0
        gb_per_hour = round((size_bytes / (1024 ** 3)) / (runtime / 60.0), 2) if runtime > 0 and size_bytes > 0 else None
        q_name = ((mf.get("quality") or {}).get("quality") or {}).get("name")
        mi = mf.get("mediaInfo") or {}
        res = _parse_resolution(q_name, mi)
        added = mf.get("dateAdded") or m.get("added")

        ratings = m.get("ratings") or {}
        imdb_r = ratings.get("imdb") or {}
        tmdb_r = ratings.get("tmdb") or {}
        rt_r = ratings.get("rottenTomatoes") or {}
        col = m.get("collection") or {}

        rows.append({
            "uid": f"movie:{m['id']}",
            "media_type": "movie",
            "arr_id": m["id"],
            "title": m.get("title") or "Untitled",
            "sort_title": (m.get("sortTitle") or m.get("title") or "").lower(),
            "year": m.get("year"),
            "added_at": added,
            "days_in_library": _parse_iso_days_ago(added),
            "size_bytes": int(size_bytes),
            "runtime_min": runtime,
            "gb_per_hour": gb_per_hour,
            "quality": q_name,
            "resolution": res,
            "video_codec": mi.get("videoCodec"),
            "episode_file_count": None,
            "episode_count": None,
            "season_count": None,
            "series_status": None,
            "series_type": None,
            "imdb_id": m.get("imdbId"),
            "tmdb_id": m.get("tmdbId"),
            "tvdb_id": None,
            "imdb_rating": imdb_r.get("value") if imdb_r.get("value") else None,
            "imdb_votes": imdb_r.get("votes") if imdb_r.get("votes") else None,
            "tmdb_rating": tmdb_r.get("value") if tmdb_r.get("value") else None,
            "tmdb_votes": tmdb_r.get("votes") if tmdb_r.get("votes") else None,
            "rt_score": rt_r.get("value") if rt_r.get("value") else None,
            "popularity": m.get("popularity"),
            "genres_json": json.dumps(m.get("genres") or []),
            "tags_json": json.dumps([tag_map.get(tid, str(tid)) for tid in (m.get("tags") or [])]),
            "collection_name": col.get("title") if isinstance(col, dict) else None,
            "monitored": 1 if m.get("monitored") else 0,
            "path": m.get("path"),
            "root_folder": m.get("rootFolderPath"),
            "original_language": (m.get("originalLanguage") or {}).get("name"),
            "poster_url": _extract_poster(m.get("images")),
            "updated_at": ts,
        })
    return rows


async def _fetch_sonarr(client: httpx.AsyncClient, url: str, key: str) -> list[dict[str, Any]]:
    headers = {"X-Api-Key": key}
    tags_r = await client.get(f"{url}/api/v3/tag", headers=headers)
    tags_r.raise_for_status()
    tag_map = {t["id"]: t["label"] for t in tags_r.json()}

    series_r = await client.get(f"{url}/api/v3/series", headers=headers)
    series_r.raise_for_status()
    series_list = series_r.json()

    ts = now_iso()
    rows = []
    for s in series_list:
        stats = s.get("statistics") or {}
        size_bytes = stats.get("sizeOnDisk") or 0
        ep_files = stats.get("episodeFileCount") or 0
        if size_bytes == 0 and ep_files == 0:
            continue
        runtime = s.get("runtime") or 0
        total_hours = (runtime * max(1, ep_files)) / 60.0 if runtime > 0 else 0
        gb_per_hour = round((size_bytes / (1024 ** 3)) / total_hours, 2) if total_hours > 0 and size_bytes > 0 else None
        ratings = s.get("ratings") or {}
        added = s.get("added")

        rows.append({
            "uid": f"series:{s['id']}",
            "media_type": "series",
            "arr_id": s["id"],
            "title": s.get("title") or "Untitled",
            "sort_title": (s.get("sortTitle") or s.get("title") or "").lower(),
            "year": s.get("year"),
            "added_at": added,
            "days_in_library": _parse_iso_days_ago(added),
            "size_bytes": int(size_bytes),
            "runtime_min": runtime,
            "gb_per_hour": gb_per_hour,
            "quality": None,
            "resolution": None,
            "video_codec": None,
            "episode_file_count": ep_files,
            "episode_count": stats.get("totalEpisodeCount") or stats.get("episodeCount") or 0,
            "season_count": stats.get("seasonCount") or 0,
            "series_status": s.get("status"),
            "series_type": s.get("seriesType"),
            "imdb_id": s.get("imdbId"),
            "tmdb_id": s.get("tmdbId"),
            "tvdb_id": s.get("tvdbId"),
            "imdb_rating": ratings.get("value") if ratings.get("value") else None,
            "imdb_votes": ratings.get("votes") if ratings.get("votes") else None,
            "tmdb_rating": None,
            "tmdb_votes": None,
            "rt_score": None,
            "popularity": None,
            "genres_json": json.dumps(s.get("genres") or []),
            "tags_json": json.dumps([tag_map.get(tid, str(tid)) for tid in (s.get("tags") or [])]),
            "collection_name": None,
            "monitored": 1 if s.get("monitored") else 0,
            "path": s.get("path"),
            "root_folder": s.get("rootFolderPath"),
            "original_language": (s.get("originalLanguage") or {}).get("name"),
            "poster_url": _extract_poster(s.get("images")),
            "updated_at": ts,
        })
    return rows


async def _fetch_plex_watch(client: httpx.AsyncClient, url: str, token: str) -> dict[str, dict[str, Any]]:
    """Fetch Plex library watch counts & lastViewedAt indexed by GUID and title+year."""
    headers = {"X-Plex-Token": token, "Accept": "application/json"}
    sec_r = await client.get(f"{url}/library/sections", headers=headers)
    sec_r.raise_for_status()
    sections = sec_r.json().get("MediaContainer", {}).get("Directory", [])

    index: dict[str, dict[str, Any]] = {}
    for sec in sections:
        stype = sec.get("type")
        if stype not in ("movie", "show"):
            continue
        key = sec.get("key")
        items_r = await client.get(
            f"{url}/library/sections/{key}/all",
            params={"includeGuids": 1},
            headers=headers,
        )
        items_r.raise_for_status()
        for it in items_r.json().get("MediaContainer", {}).get("Metadata", []):
            views = int(it.get("viewCount") or it.get("viewedLeafCount") or 0)
            last_ts = it.get("lastViewedAt")
            last_iso = datetime.fromtimestamp(int(last_ts), tz=timezone.utc).isoformat() if last_ts else None
            entry = {
                "play_count": views,
                "unique_viewers": 1 if views > 0 else 0,
                "last_watched_at": last_iso,
                "plex_rating_key": str(it.get("ratingKey") or ""),
                "watch_source": "plex",
            }
            for g in it.get("Guid") or []:
                gid = g.get("id") or ""
                if gid:
                    index[gid.lower()] = entry
            title_k = f"{'movie' if stype == 'movie' else 'series'}:{_norm_title(it.get('title', ''))}:{it.get('year') or ''}"
            index[title_k] = entry
    return index


async def _fetch_tautulli_watch(client: httpx.AsyncClient, url: str, key: str) -> dict[str, dict[str, Any]]:
    """Fetch full multi-user watch history from Tautulli."""
    index: dict[str, dict[str, Any]] = {}
    # Pull history in batches (up to 50,000 rows — covers years of homelab plays)
    start = 0
    batch = 2000
    agg: dict[str, dict[str, Any]] = {}

    while start < 50000:
        r = await client.get(
            f"{url}/api/v2",
            params={"apikey": key, "cmd": "get_history", "length": batch, "start": start},
        )
        r.raise_for_status()
        resp = r.json().get("response", {})
        if resp.get("result") != "success":
            break
        rows = resp.get("data", {}).get("data", [])
        if not rows:
            break
        for row in rows:
            mtype = row.get("media_type")
            if mtype == "movie":
                t_key = f"movie:{_norm_title(row.get('title', ''))}:{row.get('year') or ''}"
                rkey = str(row.get("rating_key") or "")
            elif mtype == "episode":
                t_key = f"series:{_norm_title(row.get('grandparent_title', ''))}:{row.get('year') or ''}"
                rkey = str(row.get("grandparent_rating_key") or "")
            else:
                continue

            # Only count meaningful plays (>= 20% watched or watched_status == 1)
            pct = row.get("percent_complete") or 0
            if pct < 20 and row.get("watched_status") != 1:
                continue

            ts = int(row.get("stopped") or row.get("date") or 0)
            user = row.get("user") or "unknown"
            for k in filter(None, [t_key, f"rk:{rkey}" if rkey else None]):
                cur = agg.setdefault(k, {"plays": 0, "users": set(), "last_ts": 0, "rkey": rkey})
                cur["plays"] += 1
                cur["users"].add(user)
                if ts > cur["last_ts"]:
                    cur["last_ts"] = ts

        if len(rows) < batch:
            break
        start += batch

    for k, v in agg.items():
        last_iso = datetime.fromtimestamp(v["last_ts"], tz=timezone.utc).isoformat() if v["last_ts"] else None
        index[k] = {
            "play_count": v["plays"],
            "unique_viewers": len(v["users"]),
            "last_watched_at": last_iso,
            "plex_rating_key": v["rkey"],
            "watch_source": "tautulli",
        }
    return index


async def run_full_sync() -> dict[str, Any]:
    """Sync Radarr, Sonarr, Plex, and Tautulli into SQLite."""
    cfg = get_runtime_settings()
    started = now_iso()
    with get_conn() as conn:
        cur = conn.execute(
            "INSERT INTO sync_runs(started_at, status) VALUES (?, 'running')",
            (started,),
        )
        run_id = cur.lastrowid

    errors: list[str] = []
    items: list[dict[str, Any]] = []
    movies_count = 0
    series_count = 0
    plex_idx: dict[str, dict[str, Any]] = {}
    taut_idx: dict[str, dict[str, Any]] = {}

    async with httpx.AsyncClient(timeout=60.0, verify=False) as client:
        if cfg.get("radarr_url") and cfg.get("radarr_api_key"):
            try:
                m_rows = await _fetch_radarr(client, cfg["radarr_url"], cfg["radarr_api_key"])
                movies_count = len(m_rows)
                items.extend(m_rows)
            except Exception as e:
                errors.append(f"Radarr: {e}")

        if cfg.get("sonarr_url") and cfg.get("sonarr_api_key"):
            try:
                s_rows = await _fetch_sonarr(client, cfg["sonarr_url"], cfg["sonarr_api_key"])
                series_count = len(s_rows)
                items.extend(s_rows)
            except Exception as e:
                errors.append(f"Sonarr: {e}")

        if cfg.get("plex_url") and cfg.get("plex_token"):
            try:
                plex_idx = await _fetch_plex_watch(client, cfg["plex_url"], cfg["plex_token"])
            except Exception as e:
                errors.append(f"Plex: {e}")

        if cfg.get("tautulli_url") and cfg.get("tautulli_api_key"):
            try:
                taut_idx = await _fetch_tautulli_watch(client, cfg["tautulli_url"], cfg["tautulli_api_key"])
            except Exception as e:
                errors.append(f"Tautulli: {e}")

    watch_connected = bool(plex_idx or taut_idx)
    watch_matched = 0

    for it in items:
        match = None
        # 1. Try Plex GUID match first (most accurate)
        if plex_idx:
            for gkey in filter(None, [
                f"imdb://{it['imdb_id']}".lower() if it.get("imdb_id") else None,
                f"tmdb://{it['tmdb_id']}".lower() if it.get("tmdb_id") else None,
                f"tvdb://{it['tvdb_id']}".lower() if it.get("tvdb_id") else None,
                f"{it['media_type']}:{_norm_title(it['title'])}:{it.get('year') or ''}",
            ]):
                if gkey in plex_idx:
                    match = dict(plex_idx[gkey])
                    break

        # 2. Enrich / override with Tautulli (multi-user history)
        if taut_idx:
            t_match = None
            if match and match.get("plex_rating_key") and f"rk:{match['plex_rating_key']}" in taut_idx:
                t_match = taut_idx[f"rk:{match['plex_rating_key']}"]
            else:
                tk = f"{it['media_type']}:{_norm_title(it['title'])}:{it.get('year') or ''}"
                if tk in taut_idx:
                    t_match = taut_idx[tk]
            if t_match:
                if match:
                    match["play_count"] = max(match["play_count"], t_match["play_count"])
                    match["unique_viewers"] = max(match["unique_viewers"], t_match["unique_viewers"])
                    if t_match["last_watched_at"] and (
                        not match["last_watched_at"] or t_match["last_watched_at"] > match["last_watched_at"]
                    ):
                        match["last_watched_at"] = t_match["last_watched_at"]
                    match["watch_source"] = "plex+tautulli"
                else:
                    match = dict(t_match)

        if match:
            watch_matched += 1
            it["play_count"] = match["play_count"]
            it["unique_viewers"] = match["unique_viewers"]
            it["last_watched_at"] = match["last_watched_at"]
            it["days_since_watched"] = _parse_iso_days_ago(match["last_watched_at"])
            it["watch_source"] = match["watch_source"]
            it["plex_rating_key"] = match.get("plex_rating_key")
        else:
            it["play_count"] = 0
            it["unique_viewers"] = 0
            it["last_watched_at"] = None
            it["days_since_watched"] = None
            it["watch_source"] = "connected-unwatched" if watch_connected else None
            it["plex_rating_key"] = None

    # Persist into SQLite (replace stale items from synced sources)
    if items:
        cols = list(items[0].keys())
        placeholders = ",".join(["?"] * len(cols))
        updates = ",".join(f"{c}=excluded.{c}" for c in cols if c != "uid")
        sql = f"INSERT INTO media_items({','.join(cols)}) VALUES ({placeholders}) ON CONFLICT(uid) DO UPDATE SET {updates}"
        seen_uids = {it["uid"] for it in items}
        with get_conn() as conn:
            conn.executemany(sql, [tuple(it[c] for c in cols) for it in items])
            # Remove items that no longer exist in synced Arr instances
            existing = [r["uid"] for r in conn.execute("SELECT uid FROM media_items").fetchall()]
            stale = [u for u in existing if u not in seen_uids]
            if stale:
                conn.executemany("DELETE FROM media_items WHERE uid=?", [(u,) for u in stale])
                conn.executemany("DELETE FROM queue_items WHERE uid=?", [(u,) for u in stale])

    status = "ok" if not errors else ("partial" if items else "error")
    detail = "; ".join(errors) if errors else "Sync completed"
    finished = now_iso()
    with get_conn() as conn:
        conn.execute(
            "UPDATE sync_runs SET finished_at=?, status=?, movies_count=?, series_count=?, watch_matched=?, detail=? WHERE id=?",
            (finished, status, movies_count, series_count, watch_matched, detail, run_id),
        )

    return {
        "run_id": run_id,
        "status": status,
        "movies_count": movies_count,
        "series_count": series_count,
        "watch_matched": watch_matched,
        "watch_connected": watch_connected,
        "detail": detail,
        "finished_at": finished,
    }
