"""Configuration loader combining environment variables and SQLite overrides."""
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

DATA_DIR = Path(os.getenv("DATA_DIR", str(Path(__file__).resolve().parent.parent / "data")))
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "unhoardarr.db"

ENV_DEFAULTS = {
    "radarr_url": os.getenv("RADARR_URL", "").rstrip("/"),
    "radarr_api_key": os.getenv("RADARR_API_KEY", ""),
    "sonarr_url": os.getenv("SONARR_URL", "").rstrip("/"),
    "sonarr_api_key": os.getenv("SONARR_API_KEY", ""),
    "tautulli_url": os.getenv("TAUTULLI_URL", "").rstrip("/"),
    "tautulli_api_key": os.getenv("TAUTULLI_API_KEY", ""),
    "plex_url": os.getenv("PLEX_URL", "").rstrip("/"),
    "plex_token": os.getenv("PLEX_TOKEN", ""),
    "dry_run_default": os.getenv("DRY_RUN_DEFAULT", "true").lower() in ("1", "true", "yes"),
}
