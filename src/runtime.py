"""Runtime helpers: env detection, paths, API key, sqlite cache init.

Portable across Kaggle, Colab, and local. Single source of truth for paths
so notebook code never hardcodes them.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path


def detect_env() -> str:
    if "KAGGLE_KERNEL_RUN_TYPE" in os.environ or Path("/kaggle").exists():
        return "kaggle"
    if "COLAB_GPU" in os.environ or "COLAB_RELEASE_TAG" in os.environ:
        return "colab"
    return "local"


def _kaggle_search(filename: str) -> Path | None:
    """Find a file by name anywhere under /kaggle/input/, regardless of dataset slug depth."""
    root = Path("/kaggle/input")
    if not root.exists():
        return None
    for hit in root.rglob(filename):
        if hit.is_file():
            return hit
    return None


def _kaggle_search_dir(dirname: str) -> Path | None:
    """Find a directory by name anywhere under /kaggle/input/."""
    root = Path("/kaggle/input")
    if not root.exists():
        return None
    for hit in root.rglob(dirname):
        if hit.is_dir():
            return hit
    return None


def project_root() -> Path:
    env = detect_env()
    if env == "kaggle":
        # Prefer a dataset that contains the PDFs (auto-discover by dataset slug).
        d = _kaggle_search_dir("Sample_PsO_ADS_Track")
        if d is not None:
            # The project root is the dataset folder containing Data_PsO_ADS_Track/
            # but we treat /kaggle/working as the writable root for outputs.
            return Path("/kaggle/working")
        return Path("/kaggle/working")
    if env == "colab":
        for c in (Path("/content/ADS"), Path("/content/drive/MyDrive/ADS")):
            if c.exists():
                return c
        return Path("/content")
    return Path(__file__).resolve().parent.parent


def data_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        d = _kaggle_search_dir("Sample_PsO_ADS_Track")
        if d is not None:
            return d
    root = project_root()
    for c in (
        root / "Data_PsO_ADS_Track" / "Sample_PsO_ADS_Track",
        root / "Sample_PsO_ADS_Track",
    ):
        if c.exists():
            return c
    return root / "Data_PsO_ADS_Track" / "Sample_PsO_ADS_Track"


def business_rules_path() -> Path:
    env = detect_env()
    if env == "kaggle":
        hit = _kaggle_search("PA_Business_Rules.xlsx")
        if hit is not None:
            return hit
    root = project_root()
    candidate = root / "PA_Business_Rules.xlsx"
    if candidate.exists():
        return candidate
    return candidate


def cache_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        d = Path("/kaggle/working/cache")
    elif env == "colab":
        d = Path("/content/cache")
    else:
        d = project_root() / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def results_dir() -> Path:
    env = detect_env()
    if env == "kaggle":
        d = Path("/kaggle/working")
    elif env == "colab":
        d = Path("/content")
    else:
        d = project_root()
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_api_key() -> str:
    for var in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        v = os.environ.get(var)
        if v:
            return v

    env = detect_env()
    if env == "kaggle":
        try:
            from kaggle_secrets import UserSecretsClient  # type: ignore

            for label in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                try:
                    return UserSecretsClient().get_secret(label)
                except Exception:
                    continue
        except ImportError:
            pass
    if env == "colab":
        try:
            from google.colab import userdata  # type: ignore

            for label in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                try:
                    return userdata.get(label)
                except Exception:
                    continue
        except ImportError:
            pass

    raise RuntimeError(
        "No Gemini API key found. Set GEMINI_API_KEY env var, or add it to Kaggle Secrets / Colab userdata."
    )


def open_cache(db_path: Path | None = None) -> sqlite3.Connection:
    """Open the sqlite cache with WAL mode so a Kaggle/Colab kill won't corrupt it."""
    db = db_path or (cache_dir() / "gemini.sqlite")
    conn = sqlite3.connect(str(db), timeout=30.0)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS gemini_cache (
            cache_key TEXT PRIMARY KEY,
            file_id TEXT NOT NULL,
            brand TEXT NOT NULL,
            param TEXT NOT NULL,
            prompt_hash TEXT NOT NULL,
            response_json TEXT NOT NULL,
            model TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_file_brand ON gemini_cache(file_id, brand);"
    )
    conn.commit()
    return conn


def runtime_info() -> dict:
    return {
        "env": detect_env(),
        "project_root": str(project_root()),
        "data_dir": str(data_dir()),
        "business_rules_path": str(business_rules_path()),
        "cache_dir": str(cache_dir()),
        "results_dir": str(results_dir()),
        "data_dir_exists": data_dir().exists(),
        "business_rules_exists": business_rules_path().exists(),
    }


if __name__ == "__main__":
    import json

    print(json.dumps(runtime_info(), indent=2))
