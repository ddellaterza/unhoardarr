# Unhoardarr

**Self-hosted `*arr` stack media triage & safe cleanup dashboard for Radarr, Sonarr, Plex, and Tautulli.**

> **Disclosure:** This application was **AI-generated** (vibe-coded with AI assistance for personal homelab use). It is shared publicly in case others find it useful — please review the code and test with **Dry Run** (enabled by default) before running live deletions against your own library.

Unhoardarr helps you reclaim storage space on large media servers without blindly nuking content. It scans your Radarr and Sonarr libraries, enriches every title with Plex/Tautulli watch history, scores each movie and show on how safe it is to delete, and lets you filter, plan an exact GB target to free, and safely delete via the Radarr/Sonarr APIs.

---

## Screenshots

### Explore, Multi-Factor Filtering & Target-GB Goal Planner
![Unhoardarr Explore & Triage](docs/screenshots/explore.png)

### Transparent Prune Score Breakdown & Adjustable Weights
![Unhoardarr Score Breakdown](docs/screenshots/breakdown.png)

### Staging Queue & Safe Dry-Run Preview
![Unhoardarr Staging Queue & Dry Run](docs/screenshots/queue.png)

---

## Key Features

- **Multi-Source Library Sync**
  - Pulls movies from **Radarr v3** (size, quality, resolution, codec, GB/hr, IMDb/TMDB/RT ratings, vote counts, TMDB popularity, genres, tags, library age).
  - Pulls series from **Sonarr v3** (total size, season/episode counts, ended vs. continuing status, ratings, genres, tags).
  - Pulls watch history from **Plex** and **Tautulli** (play count, unique viewers, last watched date) matched by IMDb/TMDB/TVDB GUIDs with title+year fallback.
- **Transparent Prune Score (`0–100`)**
  - Scores every item across 5 adjustable factors: **Watch History**, **Obscurity** (vote count & popularity), **Rating**, **Library Age**, and **File Size**.
  - Click any score badge to inspect its exact per-factor breakdown, or adjust weights & presets live (*Balanced Cold-Storage Cleanup*, *Obscure & Low-Rated*, *Maximum Space Reclaim*, *Never Watched & Old*).
- **Multi-Select Include / Exclude Filtering**
  - Filter the entire candidate pool before both the table and Goal Planner: Media Type, Watch Status, multi-select **Quality**, **Genres**, and **Tags** (each with an **Exclude / Include** toggle), Min Size, Max IMDb Rating, Max Votes (obscurity), Min Days in Library, and Max Release Year.
- **Target-GB Goal Planner**
  - Enter a target amount of storage to free (e.g. `2000 GB`) and pick a strategy (*Safest Prune Score First*, *Balanced Score × Size*, or *Largest Files First*) to preview or auto-stage the exact titles needed.
- **Safe Staging Queue, Live Progress & Audit Log**
  - **Dry Run is enabled by default** — preview exact Radarr/Sonarr `DELETE` API calls without touching files.
  - Live deletion requires unchecking Dry Run and typing `DELETE`, with toggles for **Delete Files** and **Add Import Exclusion**.
  - Background deletion job with a **live progress bar**, freed-space counter, automatic post-delete library re-sync, **CSV export**, **Pin / Protect** locks, and a permanent **Audit Log** (with IMDb/TMDB IDs so you always have a record of what was removed).

---

## Quick Start (Docker Compose)

```bash
git clone https://github.com/ddellaterza/unhoardarr.git
cd unhoardarr
cp .env.example .env
# Edit .env with your Radarr, Sonarr, Tautulli, and/or Plex URLs and API keys
docker compose up -d --build
```

Open `http://<your-host>:8484`, verify connections in **Settings**, and click **Sync Library**.

### Adding to an Existing `*arr` Stack

```yaml
services:
  unhoardarr:
    build: ./unhoardarr
    container_name: unhoardarr
    restart: unless-stopped
    ports:
      - "8484:8484"
    volumes:
      - /appdata/unhoardarr:/app/data
    environment:
      - DATA_DIR=/app/data
      - TZ=America/Denver
      - RADARR_URL=http://radarr:7878
      - RADARR_API_KEY=${RADARR_API_KEY}
      - SONARR_URL=http://sonarr:8989
      - SONARR_API_KEY=${SONARR_API_KEY}
      - TAUTULLI_URL=http://tautulli:8181
      - TAUTULLI_API_KEY=${TAUTULLI_API_KEY}
      - PLEX_URL=http://plex:32400
      - PLEX_TOKEN=${PLEX_TOKEN}
      - DRY_RUN_DEFAULT=true
```

> **Note:** Credentials can be supplied via environment variables or configured directly in the **Settings** tab (stored locally in SQLite under `/app/data/unhoardarr.db`).

---

## Local Development

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8484 --reload
```

---

## Tech Stack

- **Backend:** Python, FastAPI, Uvicorn, HTTPX, SQLite (WAL mode)
- **Frontend:** Single-page dark-mode dashboard served directly by FastAPI (zero separate frontend build step)

## License

[MIT](LICENSE)
