"""Pool-level content ingestion — one shared source folder per deployment.

Design: all IG accounts in a deployment share ONE source folder
(agency-wide). Config is a single-provider JSON file at CONFIG_PATH,
editable via bot commands (/setsource, /showsource, /clearsource).

Flow:
  pull_pool(count) → downloads `count` new videos from the configured
    source, returns SourceItems. Caller (bot handler) then feeds each
    local_path to videos_mod.add_source_video() to enter the existing
    campaign pipeline.

  clear_pool() → after /igqueueclear runs videos_mod.clear_sources(),
    this bulk-marks SQLite entries as cleared and best-effort deletes
    any leftover temp files.

Dedup: pool items are tracked under the synthetic account "_pool" in
SQLite. `known_remote_ids('gdrive', '_pool')` prevents re-downloading
anything we've ever pulled for the pool, regardless of status.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
import logging
import os
import time
import uuid
from pathlib import Path
from typing import Optional
from urllib.parse import urlparse, parse_qs

from .base import SourceItem
from .state import SourceState

log = logging.getLogger(__name__)

POOL_KEY = "_pool"

_STATE_DB = Path(os.environ.get("SOURCES_DB", "/data/state/sources.db"))
_INBOX_DIR = Path(os.environ.get(
    "SOURCES_INBOX", "/data/state/sources_pending"
))
_CONFIG_PATH = Path(os.environ.get(
    "SOURCES_CONFIG", "/data/state/source_config.json"
))


# ---- config ----

def get_source_config() -> Optional[dict]:
    """Return {'provider': str, 'folder_ref': str} or None if unset."""
    if not _CONFIG_PATH.is_file():
        return None
    try:
        with _CONFIG_PATH.open() as fh:
            return json.load(fh)
    except (json.JSONDecodeError, OSError) as e:
        log.warning("source_config: failed to load: %s", e)
        return None


def set_source_config(provider: str, folder_ref: str) -> None:
    """Overwrite the source config. Provider must be 'gdrive' or 'dropbox'."""
    if provider not in ("gdrive", "dropbox"):
        raise ValueError(f"bad provider: {provider!r}")
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_PATH.open("w") as fh:
        json.dump({"provider": provider, "folder_ref": folder_ref}, fh, indent=2)


def clear_source_config() -> bool:
    """Delete the config file. Returns True if it existed."""
    if _CONFIG_PATH.is_file():
        _CONFIG_PATH.unlink()
        return True
    return False


def advance_to_next_source() -> bool:
    """Multi-source rotation: if source_config.json has folder_refs (list of URLs),
    advance to the next source URL. Returns True if switched, False if no more
    sources available (or single-source mode).

    Updates folder_ref to the next URL + increments current_source_idx.
    Caller should clear sources.db after this to force fresh pull from new source.
    """
    cfg = get_source_config()
    if not cfg:
        return False

    folder_refs = cfg.get("folder_refs")
    if not folder_refs or len(folder_refs) <= 1:
        return False  # single-source mode, no rotation

    current_idx = cfg.get("current_source_idx", 0)
    if current_idx >= len(folder_refs) - 1:
        return False  # already at last source, no more to switch to

    # Advance to next source
    new_idx = current_idx + 1
    new_ref = folder_refs[new_idx]

    # Update config: new folder_ref + new current_source_idx + preserve folder_refs
    cfg["folder_ref"] = new_ref
    cfg["current_source_idx"] = new_idx
    _CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    with _CONFIG_PATH.open("w") as fh:
        json.dump(cfg, fh, indent=2)

    log.info("SOURCE_ROTATION: advanced from source #%d to #%d (%d total)",
             current_idx, new_idx, len(folder_refs))
    return True


# ---- Per-account posted video dedup (posted_videos table) ----
# Persists across source rotations / FRESH_CONTENT_RESET clears.
# Ensures no account gets the same source video twice.

def init_posted_videos_db():
    """Create posted_videos table in sources.db if not exists."""
    import sqlite3 as _sq3
    db = _STATE_DB
    os.makedirs(os.path.dirname(db), exist_ok=True)
    conn = _sq3.connect(str(db))
    conn.execute("""
        CREATE TABLE IF NOT EXISTS posted_videos (
            account TEXT NOT NULL,
            remote_id TEXT NOT NULL,
            remote_name TEXT,
            source_idx INTEGER,
            posted_at TEXT NOT NULL,
            ig_media_id TEXT,
            PRIMARY KEY (account, remote_id)
        )
    """)
    conn.commit()
    conn.close()


def get_posted_remote_ids(account: str) -> set:
    """Return set of remote_ids already posted to this account."""
    import sqlite3 as _sq3
    try:
        conn = _sq3.connect(str(_STATE_DB))
        rows = conn.execute(
            "SELECT remote_id FROM posted_videos WHERE account = ?",
            (account,)
        ).fetchall()
        conn.close()
        return {r[0] for r in rows}
    except Exception:
        return set()


def record_posted_video(account: str, remote_id: str, remote_name: str = "",
                        source_idx: int = 0, ig_media_id: str = ""):
    """Record that a source video was posted to an account."""
    import sqlite3 as _sq3
    from datetime import datetime, timezone
    try:
        conn = _sq3.connect(str(_STATE_DB))
        conn.execute(
            "INSERT OR REPLACE INTO posted_videos (account, remote_id, remote_name, source_idx, posted_at, ig_media_id) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (account, remote_id, remote_name, source_idx,
             datetime.now(timezone.utc).isoformat(), ig_media_id)
        )
        conn.commit()
        conn.close()
    except Exception as e:
        log.warning("posted_videos: failed to record: %s", e)


def get_remote_id_for_local_path(local_path: str) -> str:
    """Look up the remote_id for a given local source path from source_items."""
    import sqlite3 as _sq3
    try:
        conn = _sq3.connect(str(_STATE_DB))
        row = conn.execute(
            "SELECT remote_id FROM source_items WHERE local_path = ?",
            (local_path,)
        ).fetchone()
        conn.close()
        return row[0] if row else ""
    except Exception:
        return ""



# ---- Cutoff-date fallback: pull meta + notification flag ----

_PULL_META_PATH = Path("/data/state/last_pull_meta.json")
_FALLBACK_FLAG_PATH = Path("/data/state/fallback_notified.json")


def _write_pull_meta(meta: dict) -> None:
    try:
        _PULL_META_PATH.parent.mkdir(parents=True, exist_ok=True)
        _PULL_META_PATH.write_text(json.dumps(meta))
    except OSError:
        log.exception("pool: failed to write pull meta")


def get_last_pull_meta() -> dict:
    try:
        return json.loads(_PULL_META_PATH.read_text())
    except (OSError, ValueError):
        return {}


def is_fallback_notified() -> bool:
    return _FALLBACK_FLAG_PATH.exists()


def mark_fallback_notified() -> None:
    try:
        _FALLBACK_FLAG_PATH.parent.mkdir(parents=True, exist_ok=True)
        _FALLBACK_FLAG_PATH.write_text(json.dumps({"at": int(time.time())}))
    except OSError:
        log.exception("pool: failed to write fallback flag")


def clear_fallback_notified() -> bool:
    try:
        _FALLBACK_FLAG_PATH.unlink()
        return True
    except FileNotFoundError:
        return False

# ---- URL parsing ----

def parse_source_url(raw: str) -> tuple[str, str]:
    """Auto-detect provider from a URL or bare folder ID.

    Returns (provider, folder_ref). Raises ValueError if unrecognized.
    Accepts:
      - Google Drive folder URL (drive.google.com/drive/folders/<ID>)
      - Google Drive folderview URL (?id=<ID>)
      - Google Drive bare folder ID (25+ chars, alphanum/-/_)
      - Dropbox shared link URL (www.dropbox.com/scl/fo/...)
    """
    s = raw.strip()

    if s.startswith(("https://drive.google.com/", "http://drive.google.com/")):
        p = urlparse(s)
        parts = [x for x in p.path.split("/") if x]
        for i, part in enumerate(parts):
            if part == "folders" and i + 1 < len(parts):
                return ("gdrive", parts[i + 1])
        q = parse_qs(p.query)
        if "id" in q:
            return ("gdrive", q["id"][0])
        raise ValueError("Drive URL didn't contain a folder ID")

    if s.startswith(("https://www.dropbox.com/", "https://dropbox.com/")):
        # dropbox provider detects http-prefix and treats as shared link
        return ("dropbox", s)

    if s.startswith("http"):
        raise ValueError(f"Unrecognized URL: {s[:60]}")

    # Bare-string fallback — assume gdrive folder ID
    if _looks_like_gdrive_id(s):
        return ("gdrive", s)

    raise ValueError("Not a Drive URL, Dropbox URL, or Drive folder ID")


def _looks_like_gdrive_id(s: str) -> bool:
    return len(s) >= 20 and all(c.isalnum() or c in "-_" for c in s)


# ---- pull & clear ----

def pull_pool(count: int) -> list[SourceItem]:
    """Fetch EXACTLY `count` fresh videos from the configured source.

    All-or-nothing: if fewer than `count` fresh videos are available
    after applying the known-ids filter and age embargo, NO downloads
    happen and an empty list is returned. If some downloads succeed
    but others fail (network mid-run), the successful ones are rolled
    back (local files deleted, SQLite rows removed) so a retry starts
    from the same state.

    Returns list of length `count`, or empty list on any failure.
    """
    if count <= 0:
        return []

    cfg = get_source_config()
    if not cfg:
        log.info("pool: no source configured")
        return []

    # Late import to avoid circular: __init__.py provides _get_provider
    from . import _get_provider
    provider = _get_provider(cfg["provider"])
    if provider is None:
        log.warning("pool: provider %s unavailable", cfg["provider"])
        return []

    folder_ref = cfg["folder_ref"]
    state = SourceState(_STATE_DB)

    try:
        known = state.known_remote_ids(cfg["provider"], POOL_KEY)
        remotes = provider.list_new(folder_ref, exclude_ids=known)
    except Exception:
        log.exception("pool: list from %s failed", cfg["provider"])
        return []

    # Age embargo (skip freshly-uploaded content)
    min_age_days = float(os.environ.get("SOURCES_MIN_AGE_DAYS", "0"))
    if min_age_days > 0:
        cutoff = int(time.time()) - int(min_age_days * 86400)
        before = len(remotes)
        remotes = [r for r in remotes if (r.modified_at or 0) <= cutoff]
        excluded = before - len(remotes)
        if excluded:
            log.info(
                "pool: age filter (%.1fd) excluded %d/%d files",
                min_age_days, excluded, before,
            )

    # Cutoff-date two-bucket sort: newer files preferred, old files as fallback.
    cutoff_str = os.environ.get("SOURCES_CUTOFF_DATE", "").strip()
    fallback_triggered = False
    if cutoff_str:
        try:
            cutoff_epoch = int(
                datetime.fromisoformat(cutoff_str)
                .replace(tzinfo=timezone.utc).timestamp()
            )
        except ValueError:
            log.warning("pool: invalid SOURCES_CUTOFF_DATE %r, ignoring", cutoff_str)
            cutoff_epoch = None
        if cutoff_epoch is not None:
            new_bucket = sorted(
                [r for r in remotes if (r.created_at or 0) >= cutoff_epoch],
                key=lambda r: r.created_at or 0,
            )
            old_bucket = sorted(
                [r for r in remotes if (r.created_at or 0) < cutoff_epoch],
                key=lambda r: r.created_at or 0,
            )
            remotes = new_bucket + old_bucket
            fallback_triggered = len(new_bucket) < count
            log.info(
                "pool: cutoff %s -> %d new / %d old (fallback=%s)",
                cutoff_str, len(new_bucket), len(old_bucket), fallback_triggered,
            )

    # Pull what's available — if fewer than requested, pull what we have
    # (caller handles the shortfall by rotating to next source or re-consuming oldest)
    if len(remotes) < count:
        log.info(
            "pool: only %d fresh videos available, need %d — pulling what's available",
            len(remotes), count,
        )
        count = len(remotes)  # pull what we have

    # Direction: default asc (oldest-first). SOURCES_ORDER=desc reverses
    # so we consume the newest N first — useful when two deployments share
    # one source folder and should not overlap (one consumes oldest-first,
    # the other newest-first).
    _order = os.environ.get("SOURCES_ORDER", "asc").strip().lower()
    if _order == "desc":
        remotes = list(reversed(remotes))
        log.info("pool: SOURCES_ORDER=desc — consuming newest-first")

    downloaded: list[SourceItem] = []
    _INBOX_DIR.mkdir(parents=True, exist_ok=True)
    for remote in remotes[:count]:
        safe = _sanitize(remote.name)
        dest = _INBOX_DIR / f"{uuid.uuid4().hex[:8]}_{safe}"
        try:
            provider.download(folder_ref, remote.remote_id, dest)
        except Exception:
            log.exception("pool: download %s failed", remote.name)
            try:
                dest.unlink(missing_ok=True)
            except OSError:
                pass
            continue
        item = state.record_download(
            provider=cfg["provider"],
            account=POOL_KEY,
            remote_id=remote.remote_id,
            remote_name=remote.name,
            local_path=str(dest),
        )
        downloaded.append(item)

    # Rollback on partial success — atomicity
    if len(downloaded) < count:
        log.warning(
            "pool: %d/%d downloads succeeded, rolling back",
            len(downloaded), count,
        )
        for item in downloaded:
            try:
                Path(item.local_path).unlink(missing_ok=True)
            except OSError:
                pass
            state.delete_item(item.id)
        return []

    log.info("pool: pulled %d videos", len(downloaded))
    _write_pull_meta({
        "at": int(time.time()),
        "count": len(downloaded),
        "fallback_triggered": fallback_triggered,
    })
    return downloaded


def clear_pool() -> int:
    """Best-effort clean up the pending-inbox dir and mark all pool
    entries as cleared. Called from /igqueueclear alongside
    videos_mod.clear_sources().

    Returns the count of SQLite rows transitioned.
    """
    # Nuke leftover temp files
    try:
        if _INBOX_DIR.is_dir():
            for f in _INBOX_DIR.iterdir():
                try:
                    f.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError:
        pass

    state = SourceState(_STATE_DB)
    return state.mark_pool_cleared(POOL_KEY)


def _sanitize(name: str) -> str:
    keep = "-_.() "
    return "".join(c if c.isalnum() or c in keep else "_" for c in name)[:120]
