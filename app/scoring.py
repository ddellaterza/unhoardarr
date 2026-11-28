"""Multi-factor Prune Score engine and Target-GB Goal Planner."""
import math
from typing import Any

DEFAULT_WEIGHTS = {
    "watch": 35,       # Unwatched / stale watch history
    "obscurity": 25,   # Low vote count & low TMDB popularity ("movies people wouldn't look for")
    "rating": 20,      # Low IMDb / TMDB rating
    "age": 10,         # Sitting in library for years
    "size": 10,        # Large footprint / storage bang-for-buck
}

PRESETS: dict[str, dict[str, Any]] = {
    "balanced": {
        "label": "Balanced Cold-Storage Cleanup",
        "description": "Balances unwatched status, obscurity, low ratings, age, and size.",
        "weights": {"watch": 35, "obscurity": 25, "rating": 20, "age": 10, "size": 10},
    },
    "obscure_low_rated": {
        "label": "Obscure & Low-Rated",
        "description": "Targets niche, rarely searched, lower-rated titles first.",
        "weights": {"watch": 20, "obscurity": 40, "rating": 30, "age": 5, "size": 5},
    },
    "space_reclaim": {
        "label": "Maximum Space Reclaim",
        "description": "Prioritizes huge unwatched movies & shows to free TB fast.",
        "weights": {"watch": 30, "obscurity": 15, "rating": 10, "age": 10, "size": 35},
    },
    "unwatched_stale": {
        "label": "Never Watched & Old",
        "description": "Focuses on titles sitting in your library for years with zero plays.",
        "weights": {"watch": 50, "obscurity": 15, "rating": 10, "age": 20, "size": 5},
    },
}


def _watch_component(item: dict[str, Any]) -> tuple[float, str]:
    plays = item.get("play_count") or 0
    viewers = item.get("unique_viewers") or 0
    days_sw = item.get("days_since_watched")
    if plays == 0:
        return 100.0, "Never watched"
    # Watched at least once — score depends on recency and how many users watched
    if days_sw is None:
        base = 35.0
    elif days_sw >= 1095:
        base = 80.0
    elif days_sw >= 730:
        base = 65.0
    elif days_sw >= 365:
        base = 45.0
    elif days_sw >= 180:
        base = 20.0
    else:
        base = 0.0
    # Penalize (protect) titles watched multiple times or by multiple users
    penalty = min(40.0, max(0, plays - 1) * 12.0 + max(0, viewers - 1) * 15.0)
    score = max(0.0, base - penalty)
    label = f"{plays} play{'s' if plays != 1 else ''}"
    if days_sw is not None:
        label += f", {days_sw}d ago"
    return score, label


def _obscurity_component(item: dict[str, Any]) -> tuple[float, str]:
    """Higher score = more obscure / fewer people searching for it."""
    votes = item.get("imdb_votes") or item.get("tmdb_votes") or 0
    pop = item.get("popularity")

    # Log-scale vote count:
    #   0 votes -> 100
    #   500 votes -> ~82
    #   5,000 votes -> ~62
    #   25,000 votes -> ~45
    #   100,000 votes -> ~26
    #   500,000+ votes -> ~0-8
    if votes <= 0:
        vote_score = 95.0
    else:
        log_v = math.log10(max(1, votes))
        # log10(100)=2, log10(1000000)=6
        vote_score = max(0.0, min(100.0, (6.0 - log_v) / 4.2 * 100.0))

    if pop is not None and pop > 0:
        # TMDB popularity: <2 very niche, 2-10 low, 10-30 moderate, 50+ popular
        pop_score = max(0.0, min(100.0, (2.0 - math.log10(max(0.5, pop))) / 2.3 * 100.0))
        score = 0.7 * vote_score + 0.3 * pop_score
    else:
        score = vote_score

    if votes >= 100_000:
        lbl = f"Mainstream ({votes:,} votes)"
    elif votes >= 20_000:
        lbl = f"Known ({votes:,} votes)"
    elif votes >= 3_000:
        lbl = f"Niche ({votes:,} votes)"
    elif votes > 0:
        lbl = f"Very obscure ({votes:,} votes)"
    else:
        lbl = "No vote data"
    return round(score, 1), lbl


def _rating_component(item: dict[str, Any]) -> tuple[float, str]:
    rating = item.get("imdb_rating") or item.get("tmdb_rating")
    if not rating or rating <= 0:
        return 55.0, "Unrated"
    # 4.0 or below -> 100; 6.0 -> 60; 7.5 -> 20; 8.5+ -> 0
    if rating <= 4.0:
        score = 100.0
    elif rating >= 8.5:
        score = 0.0
    else:
        score = max(0.0, min(100.0, (8.5 - rating) / 4.5 * 100.0))
    return round(score, 1), f"Rated {rating:.1f}/10"


def _age_component(item: dict[str, Any]) -> tuple[float, str]:
    days = item.get("days_in_library")
    if days is None:
        return 50.0, "Unknown age"
    if days < 30:
        return 0.0, f"Added {days}d ago (new)"
    if days < 90:
        return 15.0, f"Added {days}d ago"
    if days < 365:
        return 45.0, f"Added {days}d ago"
    if days < 730:
        return 75.0, f"In library {days / 365:.1f}y"
    return 100.0, f"In library {days / 365:.1f}y"


def _size_component(item: dict[str, Any]) -> tuple[float, str]:
    size_gb = (item.get("size_bytes") or 0) / (1024 ** 3)
    if size_gb <= 0:
        return 0.0, "0 GB"
    if item.get("media_type") == "series":
        # 5 GB -> ~10, 50 GB -> ~55, 200+ GB -> 100
        score = min(100.0, math.log1p(size_gb) / math.log1p(250.0) * 100.0)
    else:
        # Movie: 1 GB -> ~15, 10 GB -> ~55, 50+ GB -> 100
        score = min(100.0, math.log1p(size_gb) / math.log1p(60.0) * 100.0)
    return round(score, 1), f"{size_gb:.1f} GB"


def score_item(
    item: dict[str, Any],
    weights: dict[str, float] | None = None,
    has_watch_data: bool = True,
) -> dict[str, Any]:
    """Compute a 0-100 Prune Score and transparent breakdown for a single media item."""
    w = dict(DEFAULT_WEIGHTS)
    if weights:
        for k in w:
            if k in weights and weights[k] is not None:
                w[k] = max(0.0, float(weights[k]))

    if not has_watch_data:
        w["watch"] = 0.0

    total_w = sum(w.values()) or 1.0

    watch_s, watch_lbl = _watch_component(item) if has_watch_data else (0.0, "No watch source")
    obsc_s, obsc_lbl = _obscurity_component(item)
    rate_s, rate_lbl = _rating_component(item)
    age_s, age_lbl = _age_component(item)
    size_s, size_lbl = _size_component(item)

    weighted = (
        watch_s * w["watch"]
        + obsc_s * w["obscurity"]
        + rate_s * w["rating"]
        + age_s * w["age"]
        + size_s * w["size"]
    ) / total_w

    # Small bonus if series has ended (safer to delete than an ongoing show)
    if item.get("media_type") == "series" and item.get("series_status") == "continuing":
        weighted = max(0.0, weighted - 8.0)

    final_score = round(max(0.0, min(100.0, weighted)), 1)

    return {
        "score": final_score,
        "breakdown": {
            "watch": {"score": round(watch_s, 1), "weight": w["watch"], "label": watch_lbl},
            "obscurity": {"score": round(obsc_s, 1), "weight": w["obscurity"], "label": obsc_lbl},
            "rating": {"score": round(rate_s, 1), "weight": w["rating"], "label": rate_lbl},
            "age": {"score": round(age_s, 1), "weight": w["age"], "label": age_lbl},
            "size": {"score": round(size_s, 1), "weight": w["size"], "label": size_lbl},
        },
    }


def plan_target_reclaim(
    scored_items: list[dict[str, Any]],
    target_gb: float,
    strategy: str = "score",
) -> dict[str, Any]:
    """Select items from the filtered candidate list until target_gb is reached."""
    target_bytes = int(max(0.0, target_gb) * (1024 ** 3))
    eligible = [x for x in scored_items if (x.get("size_bytes") or 0) > 0 and not x.get("protected")]

    if strategy == "size":
        eligible.sort(key=lambda x: (x.get("size_bytes", 0), x.get("prune_score", 0)), reverse=True)
    elif strategy == "balanced":
        # Score * log(size_gb + 1) — great bang for buck without picking good movies just because they're big
        eligible.sort(
            key=lambda x: x.get("prune_score", 0) * math.log1p((x.get("size_bytes", 0) / (1024 ** 3))),
            reverse=True,
        )
    else:
        # Default: highest prune score first, tie-break by larger size
        eligible.sort(key=lambda x: (x.get("prune_score", 0), x.get("size_bytes", 0)), reverse=True)

    selected = []
    acc_bytes = 0
    movies_count = 0
    series_count = 0
    for item in eligible:
        if acc_bytes >= target_bytes:
            break
        selected.append(item)
        acc_bytes += item.get("size_bytes", 0)
        if item.get("media_type") == "movie":
            movies_count += 1
        else:
            series_count += 1

    return {
        "target_gb": round(target_gb, 2),
        "selected_gb": round(acc_bytes / (1024 ** 3), 2),
        "selected_bytes": acc_bytes,
        "count": len(selected),
        "movies_count": movies_count,
        "series_count": series_count,
        "target_met": acc_bytes >= target_bytes,
        "uids": [x["uid"] for x in selected],
        "items": selected[:200],  # preview slice
    }
