"""
scheduler.py - Queue management, schedule generation, APScheduler integration.
"""

import os
import fcntl
import json
import random
import logging
import datetime as dt
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler

log = logging.getLogger("scheduler")

DATA_DIR = os.environ.get("REELSHIFT_DATA_DIR", ".")
STATE_PATH = os.path.join(DATA_DIR, "state", "today.json")


# ---------- supported timezones ----------

TZ_ALIASES = {
    "EST": "America/New_York", "EDT": "America/New_York",
    "CST": "America/Chicago",  "CDT": "America/Chicago",
    "MST": "America/Denver",   "MDT": "America/Denver",
    "PST": "America/Los_Angeles", "PDT": "America/Los_Angeles",
    "GMT": "Etc/GMT", "UTC": "Etc/UTC",
    "EAT": "Africa/Nairobi",
    "CET": "Europe/Berlin", "CEST": "Europe/Berlin",
    "IST": "Asia/Kolkata",
    "JST": "Asia/Tokyo",
    "BST": "Europe/London",
}


def resolve_timezone(name):
    if not name:
        raise ValueError("Timezone is required")
    canonical = TZ_ALIASES.get(name.upper(), name)
    try:
        return ZoneInfo(canonical)
    except Exception:
        raise ValueError(f"Unknown timezone: {name}")


# ---------- state persistence ----------

def load_state():
    if not os.path.exists(STATE_PATH):
        return None
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def save_state(state):
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            json.dump(state, f, indent=2, default=str)
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def update_item(queue_idx, updates):
    """Atomically update one queue item's fields. Returns the updated state."""
    if not os.path.exists(STATE_PATH):
        return None
    os.makedirs(os.path.dirname(STATE_PATH), exist_ok=True)
    with open(STATE_PATH, "r+", encoding="utf-8") as f:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        try:
            f.seek(0)
            content = f.read()
            import json as _json
            state = _json.loads(content) if content else {}
            if "queue" in state and 0 <= queue_idx < len(state["queue"]):
                for k, v in updates.items():
                    state["queue"][queue_idx][k] = v
                f.seek(0)
                f.truncate()
                _json.dump(state, f, indent=2, default=str)
            return state
        finally:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def clear_state():
    if os.path.exists(STATE_PATH):
        os.remove(STATE_PATH)


# ---------- schedule input parsing ----------

def _parse_hhmm(s):
    h, m = s.split(":")
    h = int(h); m = int(m)
    if not (0 <= h <= 23 and 0 <= m <= 59):
        raise ValueError
    return (h, m)


def parse_schedule_input(text, default_tz_name):
    parts = text.strip().split()
    if not parts:
        raise ValueError("Empty schedule input")

    tz = None
    if ":" not in parts[-1] and "-" not in parts[-1]:
        try:
            tz = resolve_timezone(parts[-1])
            parts = parts[:-1]
        except ValueError:
            raise ValueError(f"Could not parse timezone: {parts[-1]}")
    if tz is None:
        tz = resolve_timezone(default_tz_name)

    if not parts:
        raise ValueError("No times provided")

    windows = []
    for p in parts:
        if "-" in p:
            try:
                left, right = p.split("-", 1)
                start = _parse_hhmm(left)
                end = _parse_hhmm(right)
            except (ValueError, IndexError):
                raise ValueError(f"Bad range: '{p}' (expected HH:MM-HH:MM)")
            if (end[0] * 60 + end[1]) <= (start[0] * 60 + start[1]):
                raise ValueError(f"Range '{p}' end must be after start")
            windows.append((start, end))
        else:
            try:
                t = _parse_hhmm(p)
            except (ValueError, IndexError):
                raise ValueError(f"Bad time: '{p}' (expected HH:MM)")
            windows.append((t, t))

    return windows, tz


def assign_post_times(num_accounts, windows, tz, jitter_minutes=20):
    now = dt.datetime.now(tz)
    today = now.date()
    result = {}

    for post_num, ((sh, sm), (eh, em)) in enumerate(windows, start=1):
        start = dt.datetime.combine(today, dt.time(sh, sm), tzinfo=tz)
        end = dt.datetime.combine(today, dt.time(eh, em), tzinfo=tz)

        # Roll forward: if the whole window is in the past, use tomorrow's.
        # If we're mid-window, clip start to now+1min so we don't schedule in past.
        if end <= now:
            tomorrow = today + dt.timedelta(days=1)
            start = dt.datetime.combine(tomorrow, dt.time(sh, sm), tzinfo=tz)
            end = dt.datetime.combine(tomorrow, dt.time(eh, em), tzinfo=tz)
        elif start < now:
            start = now + dt.timedelta(minutes=1)

        if start == end:
            start = start - dt.timedelta(minutes=jitter_minutes)
            end = end + dt.timedelta(minutes=jitter_minutes)

        window_seconds = max(int((end - start).total_seconds()), 60)

        used = set()
        times_list = []
        max_tries = num_accounts * 20
        tries = 0
        while len(times_list) < num_accounts and tries < max_tries:
            offset = random.randint(0, window_seconds)
            if offset not in used:
                used.add(offset)
                times_list.append(start + dt.timedelta(seconds=offset))
            tries += 1
        while len(times_list) < num_accounts:
            times_list.append(start + dt.timedelta(seconds=random.randint(0, window_seconds)))

        random.shuffle(times_list)
        result[post_num] = times_list

    return result

def assign_post_times_even(
    accounts,
    num_posts,
    tz,
    start_at=None,
    account_max_offset_min=60,
    account_min_offset_min=0,
):
    """
    Distribute posts per account evenly across 24 hours,
    starting from start_at (defaults to now in tz).

    num_posts can be:
      - int: uniform posts-per-account (legacy behavior; 24/N hours apart per account)
      - list[int]: per-account ppa override (length must equal len(accounts));
                   each account spaced at 24/account_ppa hours apart

    Each account gets a DETERMINISTIC offset (idx * SOURCES_STAGGER_MIN, default 5min)
    added to every slot time so no two accounts fire within stagger_min of each other.
    For 33 accounts with default 5min stagger, total spread = 165min (2.75h) — first post
    at hour 0, last first-post at hour 2.75. Override stagger via SOURCES_STAGGER_MIN env.

    Returns dict: {post_num (1..max_ppa): {model_name: datetime}}
    Accounts with smaller ppa won't have entries at higher post_nums.
    """
    # Normalize num_posts to a per-account list
    if isinstance(num_posts, int):
        num_posts_list = [num_posts] * len(accounts)
    elif isinstance(num_posts, list):
        if len(num_posts) != len(accounts):
            raise ValueError(f"num_posts list length {len(num_posts)} != accounts {len(accounts)}")
        num_posts_list = num_posts
    else:
        raise TypeError(f"num_posts must be int or list, got {type(num_posts).__name__}")

    max_ppa = max(num_posts_list) if num_posts_list else 0
    if max_ppa < 1:
        raise ValueError("max num_posts must be >= 1")

    if start_at is None:
        start_at = dt.datetime.now(tz)
    elif start_at.tzinfo is None:
        start_at = start_at.replace(tzinfo=tz)

    # Each account gets a deterministic offset to prevent posting collisions.
    # Spread accounts evenly across the offset window so no two accounts fire
    # within `stagger_min` minutes of each other. Defaults to 5-min stagger
    # (override via SOURCES_STAGGER_MIN env var).
    # Sort accounts by model_name for stable, deterministic ordering across runs.
    stagger_min = int(os.environ.get("SOURCES_STAGGER_MIN", "5"))
    sorted_accounts = sorted(zip(accounts, num_posts_list), key=lambda ap: ap[0]["model_name"])
    account_offsets = {}
    account_ppa_map = {}
    for idx, (acc, ppa) in enumerate(sorted_accounts):
        name = acc["model_name"]
        offset_min = idx * stagger_min
        account_offsets[name] = dt.timedelta(minutes=offset_min)
        account_ppa_map[name] = ppa

    # Per-account spacing (Option C): 24/(N-1) hours apart for N>1.
    # Makes the round span the full 24h: first post at hour 0, last post at hour 24.
    # Synchronizes rounds across accounts with different ppa values — they all
    # finish at hour 24, so the next round starts immediately with no idle gap.
    # For N=1, single post at hour 0 (spacing irrelevant, only 1 post).
    account_spacing = {}
    for name, ppa in account_ppa_map.items():
        if ppa <= 1:
            account_spacing[name] = dt.timedelta(hours=24)  # placeholder; only 1 post
        else:
            account_spacing[name] = dt.timedelta(hours=24) / (ppa - 1)

    result = {}
    for post_num in range(1, max_ppa + 1):
        result[post_num] = {}
        for name, ppa in account_ppa_map.items():
            if post_num > ppa:
                continue
            # For N=1: post_num=1, (post_num-1)=0, base=start_at (single post at hour 0)
            # For N>1: post_num=1 -> hour 0; post_num=N -> hour (N-1)*24/(N-1) = 24
            base = start_at + account_spacing[name] * (post_num - 1)
            result[post_num][name] = base + account_offsets[name]
    return result

# ---------- queue building ----------

def build_queue(accounts, num_videos, ppa):
    """Build queue of (account, post_num, video_idx) items.

    ppa can be:
      - int: uniform posts-per-account (legacy behavior)
      - list[int]: per-account ppa override (length must equal len(accounts))
    """
    num_accounts = len(accounts)
    if isinstance(ppa, int):
        ppa_list = [ppa] * num_accounts
    elif isinstance(ppa, list):
        if len(ppa) != num_accounts:
            raise ValueError(f"ppa list length {len(ppa)} != num_accounts {num_accounts}")
        ppa_list = ppa
    else:
        raise TypeError(f"ppa must be int or list, got {type(ppa).__name__}")

    queue = []
    running_offset = 0
    # Per-account dedup: skip videos already posted to each account
    # Uses posted_videos table in sources.db (persists across rotations)
    import os as _os_mod
    _posted_fn = None
    try:
        # Late import to avoid circular dependency
        import sys as _sys_mod
        _sys_mod.path.insert(0, _os_mod.path.join(_os_mod.environ.get("REELSHIFT_DATA_DIR", "/data"), "..", "app"))
        from sources.pool import get_posted_remote_ids, get_remote_id_for_local_path
        _posted_fn = get_posted_remote_ids
        _remote_id_fn = get_remote_id_for_local_path
    except Exception:
        _posted_fn = None
        _remote_id_fn = None

    # Recycle mode: the configured source pool is intentionally reused
    # across campaigns, so per-account posted-video dedup must not shrink
    # the queue. Example: 63 sources recycled for 66 accounts x 5 PPA.
    try:
        from sources.pool import get_source_config as _get_source_config
        _recycle = bool((_get_source_config() or {}).get("recycle"))
    except Exception:
        _recycle = False
    if _recycle:
        _posted_fn = None
        _remote_id_fn = None

    # Build remote_id list for each video_idx (lookup from source_items)
    # NOTE: build_queue doesn't receive `state` as a param — load it via load_state()
    _video_remote_ids = []
    if _remote_id_fn:
        try:
            _build_state = load_state() or {}
            _sources_list = _build_state.get("sources", [])
            for src_path in _sources_list:
                rid = _remote_id_fn(src_path)
                _video_remote_ids.append(rid)
        except Exception:
            _video_remote_ids = []
    # If lookup failed, fall back to empty (no dedup)
    if len(_video_remote_ids) != num_videos:
        _video_remote_ids = [""] * num_videos
        _posted_fn = None  # disable dedup if lookup failed

    _skipped = 0
    for account_idx, acc in enumerate(accounts):
        account_name = acc["model_name"]
        posted_set = _posted_fn(account_name) if _posted_fn else set()
        assigned = 0
        attempts = 0
        max_attempts = num_videos * 2  # safety limit
        while assigned < ppa_list[account_idx] and attempts < max_attempts:
            attempts += 1
            video_idx = (running_offset + assigned) % num_videos
            # Check dedup: skip if this video was already posted to this account
            rid = _video_remote_ids[video_idx] if video_idx < len(_video_remote_ids) else ""
            if rid and rid in posted_set:
                _skipped += 1
                running_offset += 1  # try next video
                continue
            queue.append({
                "account": acc["model_name"],
                "ig_user_id": acc["ig_user_id"],
                "ig_access_token": acc.get("ig_access_token"),
                "post_num": assigned + 1,
                "video_idx": video_idx,
                "status": "pending",
                "variant_url": None,
                "variant_r2_key": None,
                "scheduled_at": None,
                "media_id": None,
                "caption": None,
                "error": None,
            })
            assigned += 1
            running_offset += 1
        if assigned < ppa_list[account_idx]:
            log.warning("build_queue: account %s only got %d/%d videos (dedup skipped %d)",
                        account_name, assigned, ppa_list[account_idx], _skipped)
    if _skipped > 0:
        log.info("build_queue: dedup skipped %d already-posted video assignments", _skipped)
    return queue


def queue_summary(state):
    if not state or "queue" not in state:
        return {"total": 0}
    counts = {"total": len(state["queue"])}
    for item in state["queue"]:
        counts[item["status"]] = counts.get(item["status"], 0) + 1
    return counts


# ---------- APScheduler integration ----------

class CampaignScheduler:
    def __init__(self, post_callback):
        self.scheduler = AsyncIOScheduler()
        self.post_callback = post_callback
        self.started = False

    def start(self):
        if not self.started:
            self.scheduler.start()
            self.started = True
            log.info("APScheduler started")

    def stop(self):
        if self.started:
            self.scheduler.shutdown(wait=False)
            self.started = False

    def schedule_item(self, queue_item_id, run_at):
        if run_at <= dt.datetime.now(run_at.tzinfo):
            run_at = dt.datetime.now(run_at.tzinfo) + dt.timedelta(seconds=5)
        self.scheduler.add_job(
            self._fire,
            "date",
            run_date=run_at,
            args=[queue_item_id],
            id=f"post_{queue_item_id}",
            replace_existing=True,
            misfire_grace_time=600,
        )
        log.info(f"Scheduled item {queue_item_id} for {run_at.isoformat()}")

    async def _fire(self, queue_item_id):
        try:
            await self.post_callback(queue_item_id)
        except Exception:
            log.exception(f"Post callback raised for item {queue_item_id}")

    def clear_all_jobs(self):
        # Cancel campaign/post jobs only. Preserve infrastructure jobs whose
        # loss would break the bot — notably the insights_poller
        # (followers-cache refresher). /igqueueclear and /igcampaign's residue
        # auto-clear only intend to wipe post_*/resume_*/loop_* campaign jobs;
        # wiping insights_poller froze the followers cache (bug 2026-11-19).
        for job in list(self.scheduler.get_jobs()):
            if job.id == "insights_poller":
                continue
            try:
                job.remove()
            except Exception:
                pass

    def reschedule_pending(self, state):
        if not state or "queue" not in state:
            return
        for idx, item in enumerate(state["queue"]):
            if item["status"] != "scheduled":
                continue
            if not item.get("scheduled_at"):
                continue
            try:
                run_at = dt.datetime.fromisoformat(item["scheduled_at"])
                self.schedule_item(idx, run_at)
            except Exception as e:
                log.warning(f"Could not reschedule item {idx}: {e}")
