import os
import re
import json
import asyncio
import logging
import tempfile
import time
import datetime as dt
from functools import wraps

import requests
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton
from telegram.ext import (
    Application,
    CommandHandler,
    MessageHandler,
    CallbackQueryHandler,
    ContextTypes,
    filters,
)

import captions
import accounts as accounts_mod
import videos as videos_mod
import link_downloader as link_dl_mod
import sources as sources_mod
import campaign_loop as loop_mod
import iglogin_client as iglogin_mod
import tiktok_client as tiktok_mod
import scheduler as sched_mod
import insights as insights_mod
from r2 import upload_file, delete_file
from video import process_video  # used by manual /postnow path

log = logging.getLogger("bot_worker")
TOKEN = os.getenv("IG_ACCESS_TOKEN")
BASE_URL = "https://graph.facebook.com/v25.0"

_NUMBERING_RE = re.compile(r"^\s*(?:\d+[.):\]]\s+|[-*•]\s+)")


def _strip_numbering(line):
    return _NUMBERING_RE.sub("", line).strip()


# ---------------- auth ----------------

def admin_only(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        allowed = context.application.bot_data.get("allowed_user_ids", [])
        user_id = update.effective_user.id
        if allowed and user_id not in allowed:
            target = update.message or (update.callback_query and update.callback_query.message)
            if target:
                await target.reply_text(f"⛔ Not authorized. Your Telegram ID: {user_id}")
            log.warning(f"Rejected user {user_id}")
            return
        return await func(update, context)
    return wrapper


# ---------------- helpers ----------------

def _admin_chat_id(context):
    """Return first allowed user id (used for proactive notifications)."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    return allowed[0] if allowed else None


# ---------------- basic commands ----------------

@admin_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accs = accounts_mod.list_accounts()
    s = captions.pool_status()
    state = sched_mod.load_state() or {}
    qsummary = sched_mod.queue_summary(state)

    msg = (
        f"👋 *Reelshift bot ready*\n\n"
        f"Accounts: {len(accs)}\n"
        f"Caption pool: {s['used']}/{s['total']} used, {s['remaining']} remaining\n"
        f"Today's queue: {qsummary.get('total', 0)} items "
        f"({qsummary.get('posted', 0)} posted, {qsummary.get('scheduled', 0)} scheduled)\n\n"
        f"*Daily flow:*\n"
        f"1. /igcampaign → send videos → /igcampaigngo\n"
        f"2. /igschedule → set times\n"
        f"3. Watch /today for status\n\n"
        f"Type /help for full command list."
    )
    await update.message.reply_text(msg, )


@admin_only
async def cmd_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = (
        "*Account commands*\n"
        "/myig — list IG accounts\n"
        "/igadd `<json>` — add account\n"
        "/igremove `<name>` — remove account\n\n"
        "*Caption commands*\n"
        "/igcaption `<text>` — add caption (alone for bulk)\n"
        "/captions — list captions\n"
        "/removecaption `<idx>` — delete\n"
        "/poolstatus — pool stats\n"
        "/resetpool — reset cycle\n\n"
        "*Campaign commands*\n"
        "/igcampaign — start collecting videos\n"
        "/igcampaigngo — generate variants\n"
        "/igschedule — set posting times\n"
        "/igqueuestatus — queue summary\n"
        "/igqueueclear — wipe queue + variants\n"
        "/today — brief status\n"
        "/today verbose — full per-account schedule\n"
        "/postnow — manual posting (backup)\n"
        "/cancel — cancel pending input"
    )
    await update.message.reply_text(msg, )


@admin_only
async def cmd_myig(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accs = accounts_mod.list_accounts()
    if not accs:
        await update.message.reply_text("No accounts. /igadd `{json}`", )
        return
    lines = [f"• @{a['model_name']} (`{a['ig_user_id']}`)" for a in accs]
    await update.message.reply_text("📋 Accounts:\n" + "\n".join(lines), )


@admin_only
async def cmd_igadd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    raw = update.message.text.partition(" ")[2].strip()
    if not raw:
        await update.message.reply_text(
            "Usage:\n`/igadd {\"model_name\":\"name\",\"ig_user_id\":\"178410...\"}`",
            
        )
        return
    # If no ig_access_token in payload, use the session active token (if set)
    try:
        _cfg_dict = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        _cfg_dict = None
    if isinstance(_cfg_dict, dict) and "ig_access_token" not in _cfg_dict:
        _active = context.application.bot_data.get("active_token")
        if _active:
            _cfg_dict["ig_access_token"] = _active
            raw = json.dumps(_cfg_dict)

    try:
        cfg = accounts_mod.add_account(raw)
        await update.message.reply_text(
            f"✅ Added @{cfg['model_name']} (`{cfg['ig_user_id']}`)",
            
        )
    except Exception as e:
        await update.message.reply_text(f"❌ {e}")


@admin_only
async def cmd_igremove(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /igremove <model_name>")
        return
    name = context.args[0]
    if accounts_mod.remove_account(name):
        await update.message.reply_text(f"🗑️ Removed @{name}")
    else:
        await update.message.reply_text(f"❌ @{name} not found")


# ---------------- captions ----------------

@admin_only
async def cmd_igcaption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    text = update.message.text.partition(" ")[2].strip()
    if text:
        try:
            idx = captions.add_caption(text)
            await update.message.reply_text(f"✅ Added caption #{idx}")
        except Exception as e:
            await update.message.reply_text(f"❌ {e}")
    else:
        context.user_data["awaiting_captions"] = True
        await update.message.reply_text(
            "📥 Send all captions, one per line:\n\n"
            "1. Caption one\n"
            "2. Caption two\n\n"
            "Numbers and bullets stripped automatically.\nSend /cancel to abort."
        )


@admin_only
async def cmd_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
    canceled = []
    if context.user_data.pop("awaiting_captions", None):
        canceled.append("caption import")
    if context.user_data.pop("awaiting_schedule", None):
        canceled.append("schedule input")

    if canceled:
        await update.message.reply_text("❌ Cancelled: " + ", ".join(canceled))
    else:
        await update.message.reply_text("Nothing to cancel.")


@admin_only
async def cmd_captions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    items = captions.list_captions()
    if not items:
        await update.message.reply_text("Pool empty. /igcaption `<text>`",
                                        )
        return
    lines = [f"`{i:>2}` [{'✓' if used else ' '}] {t}" for i, t, used in items]
    await _send_chunked(update.message, lines)


async def _send_chunked(msg, lines, ):
    text = "\n".join(lines)
    if len(text) <= 3900:
        await msg.reply_text(text)
        return
    chunk, size = [], 0
    for line in lines:
        if size + len(line) + 1 > 3900:
            await msg.reply_text("\n".join(chunk))
            chunk, size = [line], len(line)
        else:
            chunk.append(line)
            size += len(line) + 1
    if chunk:
        await msg.reply_text("\n".join(chunk))


@admin_only
async def cmd_removecaption(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await update.message.reply_text("Usage: /removecaption <index>")
        return
    try:
        idx = int(context.args[0])
        removed = captions.remove_caption(idx)
        await update.message.reply_text(f"✅ Removed: {removed}")
    except (ValueError, IndexError) as e:
        await update.message.reply_text(f"❌ {e}")


@admin_only
async def cmd_poolstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    s = captions.pool_status()
    await update.message.reply_text(
        f"📊 {s['used']}/{s['total']} used, {s['remaining']} remaining"
    )


@admin_only
async def cmd_resetpool(update: Update, context: ContextTypes.DEFAULT_TYPE):
    captions.reset_used()
    await update.message.reply_text("🔄 Pool reset")


# ---------------- campaign collection ----------------

# ---- Loop trigger resilience helpers (added to fix bare-mode flood-control bug) ----
# Module-level lock: when N posts complete in the same second (common in bare
# mode where posts cluster in 9-12 / 14-18 windows), each _post_cb_v3 wrapper
# fires _trigger_loop_iteration simultaneously. Without dedup, all N triggers
# call record_iteration_start() (incrementing iter_count N times), all try
# send_message, all hit RetryAfter flood control, and all try loop_mod.stop(),
# leaving the loop in a corrupted state. This lock ensures only the first
# trigger runs; the rest bail out cleanly.
_trigger_lock = asyncio.Lock()


async def _send_loop_notify(bot, chat_id, text, max_attempts=3):
    """Best-effort Telegram notification with RetryAfter retry.

    Returns True on success, False on failure. Always non-fatal — callers
    should still proceed with their actual work even if this returns False,
    because the notification is just UX, not the critical path.
    """
    from telegram.error import RetryAfter
    for attempt in range(max_attempts):
        try:
            await bot.send_message(chat_id, text)
            return True
        except RetryAfter as e:
            if attempt + 1 == max_attempts:
                log.warning(
                    "loop notify: flood control, max attempts (%d) reached; skipping",
                    max_attempts,
                )
                return False
            wait = e.retry_after + 1
            log.info(
                "loop notify: flood control, waiting %ds before retry %d/%d",
                wait, attempt + 1, max_attempts,
            )
            await asyncio.sleep(wait)
        except Exception as e:
            log.warning("loop notify: send failed (non-fatal): %s", e)
            return False
    return False


async def _trigger_loop_iteration(app):
    """Auto-start the next campaign iteration after the last post fires.

    Called by the wrapped scheduler post_cb when no more jobs are pending
    AND the loop is active. Constructs a fake /igcampaign N Update and
    dispatches through the normal handler chain so all the same logic
    (auto-pull, variants, scheduling) runs.

    Resilience features (added to fix the bare-mode flood-control bug
    where multiple posts completing in the same second caused the trigger
    to fail and the loop to silently stop):
      1. Dedupe lock: only one trigger runs at a time.
      2. Iteration runs FIRST, notification LAST — Telegram rate-limit
         no longer blocks the actual work.
      3. Notification is best-effort: failure to notify does NOT stop
         the loop, so the loop continues silently if Telegram is overloaded.
      4. RetryAfter is retried with Telegram's recommended delay before
         giving up (default 3 attempts).
    """
    import time as _time
    from datetime import datetime as _dt
    from telegram import Update, Message, Chat, User, MessageEntity

    state = loop_mod.get_state()
    if not state.get("active"):
        return
    chat_id = state.get("chat_id")
    mode = state.get("mode", "even24")
    N = state.get("N")
    if not chat_id:
        log.warning("loop trigger: state missing chat_id: %s", state)
        loop_mod.stop("state missing chat_id")
        return
    if mode == "even24" and not N:
        log.warning("loop trigger: even24 mode missing N: %s", state)
        loop_mod.stop("state missing N for even24")
        return

    # Dedupe: if another trigger is already running, skip this one.
    # This happens when N posts fire in the same second in bare mode.
    if _trigger_lock.locked():
        log.info("loop trigger: another iteration in progress, skipping this call")
        return
    async with _trigger_lock:
        loop_mod.record_iteration_start()
        it = loop_mod.get_state()["iteration_count"]
        if mode == "even24":
            log.info("loop: triggering iteration %d (even24, N=%d)", it, N)
            _notify = f"🔁 Loop iteration {it}: auto-pulling {N} new video(s) (even24)..."
            _cmd_text = f"/igcampaign {N}"
        else:  # bare
            log.info("loop: triggering iteration %d (bare)", it)
            _notify = f"🔁 Loop iteration {it}: auto-pulling 3 new videos (bare mode)..."
            _cmd_text = "/igcampaign"

        # CRITICAL: trigger the iteration FIRST, notify LAST.
        # The actual work (process_update) pulls new videos, generates
        # variants, and schedules posts. The Telegram notification is just UX.
        # Previously, send_message was called BEFORE process_update, so a
        # flood-control RetryAfter would skip the work entirely AND mark
        # the loop as stopped.
        try:
            # Build a fake Update mimicking `/igcampaign` or `/igcampaign N`
            user = User(id=chat_id, is_bot=False, first_name="loop")
            chat = Chat(id=chat_id, type=Chat.PRIVATE)
            message = Message(
                message_id=int(_time.time()),
                date=_dt.now(),
                chat=chat,
                from_user=user,
                text=_cmd_text,
                entities=(MessageEntity(type=MessageEntity.BOT_COMMAND, offset=0, length=len("/igcampaign")),),
            )
            # PTB 21.x: set_bot on Update does NOT propagate to nested Message.
            # We must set the bot on the Message directly so CommandHandler's
            # check_update() call to message.get_bot() succeeds.
            message.set_bot(app.bot)
            update = Update(update_id=int(_time.time()), message=message)
            update.set_bot(app.bot)

            await app.process_update(update)
        except Exception as e:
            # Iteration itself failed → this IS fatal, stop the loop.
            log.exception("loop iteration trigger failed")
            loop_mod.stop(f"iteration trigger raised: {e}")
            await _send_loop_notify(
                app.bot,
                chat_id,
                f"❌ Auto-loop crashed while triggering iteration {it}.\n"
                f"Loop stopped. Restart with /igcampaign N.\n\n"
                f"Error: {e}"
            )
            return

        # Notification is best-effort. If Telegram is rate-limiting, the
        # loop continues silently — the user can always /loopstatus to check.
        await _send_loop_notify(app.bot, chat_id, _notify)


@admin_only
async def cmd_looptrigger(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """DEBUG: manually invoke _trigger_loop_iteration for testing.

    Does nothing if the loop isn't active — just reports state.
    Otherwise runs the same code path that a natural "last post fired"
    event would trigger, so we can verify the mechanism without waiting.
    """
    state = loop_mod.get_state()
    if not state.get("active"):
        await update.message.reply_text(
            "ℹ️ Loop is not active. Use /igcampaign N to start one first, "
            "then /looptrigger to simulate iteration completion."
        )
        return
    await update.message.reply_text(
        f"🧪 Manually triggering loop iteration "
        f"(current count: {state.get('iteration_count', 0)})..."
    )
    await _trigger_loop_iteration(context.application)


@admin_only
async def cmd_stoploop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/stoploop — halt the auto-loop; current scheduled posts still fire."""
    state = loop_mod.get_state()
    if not state.get("active"):
        await update.message.reply_text("ℹ️ Loop is already stopped.")
        return
    loop_mod.stop("stopped by user")
    it = state.get("iteration_count", 0)
    await update.message.reply_text(
        f"🛑 Loop stopped after {it} iteration(s).\n"
        f"Currently scheduled posts will still fire, but no new campaign "
        f"will start after them."
    )


@admin_only
async def cmd_setn(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setn M — change loop N without triggering a campaign now."""
    arg = update.message.text.partition(" ")[2].strip()
    if not arg:
        await update.message.reply_text(
            "Usage: /setn <M>  (M = new posts/account, 1..100)"
        )
        return
    try:
        new_n = int(arg)
    except ValueError:
        await update.message.reply_text(f"❌ Bad number: {arg!r}")
        return
    if new_n < 1 or new_n > 100:
        await update.message.reply_text(f"❌ N must be 1..100, got {new_n}")
        return
    try:
        loop_mod.set_n(new_n)
    except RuntimeError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    await update.message.reply_text(
        f"✅ Loop N is now {new_n}. Takes effect on next iteration."
    )


@admin_only
async def cmd_loopstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/loopstatus — show current loop state."""
    state = loop_mod.get_state()
    if not state.get("active"):
        msg = "🛑 *Loop: stopped*"
        if state.get("last_error"):
            msg += f"\nLast error: `{state['last_error']}`"
        if state.get("iteration_count"):
            msg += f"\nLast run: {state.get('iteration_count', 0)} iteration(s)"
    else:
        msg = (
            f"🔁 *Loop: active*\n"
            f"Mode: `{state['mode']}`\n"
            f"N: `{state['N']}`\n"
            f"Iterations so far: `{state['iteration_count']}`\n"
            f"Last started: `{state.get('last_iteration_started_at') or '?'}`"
        )
    await update.message.reply_text(msg, parse_mode="Markdown")


@admin_only
async def cmd_setsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/setsource <url_or_id> — configure the shared source folder."""
    arg = update.message.text.partition(" ")[2].strip()
    if not arg:
        await update.message.reply_text(
            "Usage: /setsource <link_or_id>\n\n"
            "Examples:\n"
            "  /setsource https://drive.google.com/drive/folders/1AbcXyZ...\n"
            "  /setsource https://www.dropbox.com/scl/fo/...?rlkey=...\n"
            "  /setsource 1AbcXyZ...  (bare Drive folder ID)"
        )
        return
    try:
        provider, folder_ref = sources_mod.parse_source_url(arg)
    except ValueError as e:
        await update.message.reply_text(f"❌ {e}")
        return
    sources_mod.set_source_config(provider, folder_ref)
    display = folder_ref if len(folder_ref) <= 60 else folder_ref[:57] + "..."
    await update.message.reply_text(
        f"✅ Source set\n"
        f"Provider: {provider}\n"
        f"Folder: {display}"
    )


@admin_only
async def cmd_showsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/showsource — display the current shared source config."""
    cfg = sources_mod.get_source_config()
    if not cfg:
        await update.message.reply_text(
            "ℹ️ No source configured.\nUse /setsource <link> to set one."
        )
        return
    await update.message.reply_text(
        f"📁 Current source\n"
        f"Provider: {cfg['provider']}\n"
        f"Folder: {cfg['folder_ref']}"
    )


@admin_only
async def cmd_clearsource(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/clearsource — remove the shared source config."""
    if sources_mod.clear_source_config():
        await update.message.reply_text("🗑️ Source config cleared.")
    else:
        await update.message.reply_text("ℹ️ No source config was set.")


async def cmd_igcampaign(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Enter collection mode. Subsequent videos go into today's source pool."""
    # NEW: /igcampaign [N] — parse optional post count for even-24h mode
    _n_arg = update.message.text.partition(" ")[2].strip()
    igcampaign_n = None
    if _n_arg:
        try:
            igcampaign_n = int(_n_arg)
        except ValueError:
            await update.message.reply_text(f"❌ Bad N: {_n_arg!r}. Use /igcampaign or /igcampaign N (integer).")
            return
        if igcampaign_n < 1 or igcampaign_n > 100:
            await update.message.reply_text(f"❌ N must be 1..100, got {igcampaign_n}")
            return
    context.user_data["igcampaign_n"] = igcampaign_n
    # Also stash in app-level bot_data so background completion handler can read it
    context.application.bot_data["igcampaign_n"] = igcampaign_n
    
    state = sched_mod.load_state() or {}
    # V4.2: guard on pending work only, not historical posted/failed residue.
    # This lets the auto-loop start iteration N+1 after "🏁 Day complete!" without
    # tripping on yesterday's queue of already-posted items still in today.json.
    _pending_active = any(
        item.get("status") not in ("posted", "failed", "cleared")
        for item in state.get("queue", [])
    )
    if _pending_active:
        await update.message.reply_text(
            "⚠️ A campaign is in progress.\n"
            "Use /igqueueclear to wipe it before starting a new one."
        )
        return
    # Auto-clear residue if the queue is done but not manually cleared —
    # keeps sched state, R2, and sources aligned for the fresh pull below.
    if state.get("queue"):
        _scheduler = context.application.bot_data.get("sched")
        if _scheduler is not None:
            _scheduler.clear_all_jobs()
        for _item in state["queue"]:
            _key = _item.get("variant_r2_key")
            if _key:
                try:
                    delete_file(_key)
                except Exception:
                    pass
        try:
            videos_mod.clear_sources()
        except Exception:
            log.exception("auto-clear: videos_mod.clear_sources failed")
        sched_mod.clear_state()
        context.application.bot_data["collecting"] = False
        log.info("igcampaign: auto-cleared %d completed queue items", len(state["queue"]))

    # AUTO-PULL-V2: shared source pull + one-command flow.
    # /igcampaign N: pulls N videos AND immediately runs /igcampaigngo
    # (variants + scheduling). No separate /igcampaigngo needed.
    # All-or-nothing: fail cleanly if fewer than N fresh videos available.
    # No source configured → old manual behavior (backward compat).
    source_cfg = sources_mod.get_source_config()
    bot_cfg = context.application.bot_data.get("bot_config", {})
    # Smart content pull: if SKIP_VARIANTS=1 (no ffmpeg transforms),
    # each account needs UNIQUE source videos to avoid IG duplicate detection.
    # If SKIP_VARIANTS=0, ffmpeg makes each variant unique — shared videos are fine.
    _ppa_for_pull = igcampaign_n if igcampaign_n else len(bot_cfg.get("windows", []))
    # Per-account PPA override: accounts with `ppa` field in their config
    # override the deployment default. Pull count uses sum of per-account ppa.
    _accounts_list_for_ppa = accounts_mod.list_accounts()
    _per_account_ppa = [(a.get("ppa") or _ppa_for_pull) for a in _accounts_list_for_ppa]
    _has_ppa_overrides = any(a.get("ppa") for a in _accounts_list_for_ppa)
    if _ppa_for_pull and (os.getenv("SKIP_VARIANTS") == "1" or os.getenv("UNIQUE_CONTENT_PER_ACCOUNT") == "1"):
        _num_accs_pull = len(_accounts_list_for_ppa)
        videos_to_pull = sum(_per_account_ppa)
        if _has_ppa_overrides:
            log.info(f"per-account ppa: pulling {videos_to_pull} videos ({_num_accs_pull} accounts, ppa={_per_account_ppa})")
        else:
            log.info(f"SKIP_VARIANTS=1: pulling {videos_to_pull} videos ({_num_accs_pull} accounts x {_ppa_for_pull} posts — unique content per account)")
    else:
        videos_to_pull = igcampaign_n if igcampaign_n else 3
    pulled_count = 0
    if source_cfg:
        pull_status = await update.message.reply_text(
            f"🌐 Pulling {videos_to_pull} videos from {source_cfg['provider']}..."
        )
        try:
            _items = await asyncio.to_thread(sources_mod.pull_pool, videos_to_pull)
        except Exception as _e:
            context.user_data.pop("igcampaign_n", None)
            context.application.bot_data.pop("igcampaign_n", None)
            await pull_status.edit_text(f"❌ Auto-pull failed: {_e}")
            return
        # FRESH_CONTENT_RESET: auto-reset + retry + notify when not enough content
        if len(_items) < videos_to_pull:
            # Partial pull or empty — try rotating through sources to get the remaining
            _remaining = videos_to_pull - len(_items)
            _max_rotations = 10
            for _rot_attempt in range(_max_rotations):
                _source_switched = False
                try:
                    _source_switched = sources_mod.advance_to_next_source()
                    if _source_switched:
                        _rot_cfg = sources_mod.get_source_config()
                        _total_srcs = len(_rot_cfg.get("folder_refs", [])) if _rot_cfg else 1
                        _cur_src_idx = _rot_cfg.get("current_source_idx", 0) if _rot_cfg else 0
                        try:
                            await update.effective_chat.send_message(
                                f"\U0001f504 Source #{_cur_src_idx} had {len(_items)} videos \u2014 need {_remaining} more. Switched to source #{_cur_src_idx + 1} of {_total_srcs}"
                            )
                        except Exception:
                            pass
                except Exception:
                    log.exception("SOURCE_ROTATION: advance failed")

                if not _source_switched:
                    # All sources exhausted — wrap back to source #0, clear sources.db, re-consume oldest
                    try:
                        _rot_cfg = sources_mod.get_source_config()
                        if _rot_cfg and _rot_cfg.get("folder_refs"):
                            # Reset to source #0
                            _rot_cfg["current_source_idx"] = 0
                            _rot_cfg["folder_ref"] = _rot_cfg["folder_refs"][0]
                            import json as _json_rot
                            _cfg_path_rot = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "source_config.json")
                            with open(_cfg_path_rot, "w") as _fh_rot:
                                _json_rot.dump(_rot_cfg, _fh_rot, indent=2)
                            # CRITICAL: clear sources.db so all videos become "fresh" again
                            import sqlite3 as _sq3_wrap
                            _sdb_wrap = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "sources.db")
                            if os.path.exists(_sdb_wrap):
                                _db_wrap = _sq3_wrap.connect(_sdb_wrap)
                                _db_wrap.execute("DELETE FROM source_items")
                                _db_wrap.commit()
                                _db_wrap.close()
                            log.info("SOURCE_ROTATION: all sources exhausted, wrapped back to source #0 + cleared sources.db")
                            try:
                                await update.effective_chat.send_message(
                                    f"\U0001f504 All sources exhausted \u2014 wrapping back to source #1 (re-consuming oldest content)"
                                )
                            except Exception:
                                pass
                            # FIX(wrap-back): re-pull from source #0 NOW that sources.db is cleared, then break.
                            # Single-source => advance_to_next_source() returns False every iteration, so without
                            # this re-pull the loop just cleared+continued 10x and exited with _items=0
                            # => spurious "No content available from any source".
                            try:
                                _reset_items = await asyncio.to_thread(sources_mod.pull_pool, _remaining)
                                _items = _items + _reset_items
                                _remaining = videos_to_pull - len(_items)
                                log.info("SOURCE_ROTATION: after reset+clear, re-pulled " + str(len(_reset_items)) + " items; remaining=" + str(_remaining))
                            except Exception:
                                log.exception("SOURCE_ROTATION: re-pull after reset failed")
                            break  # single-source: clear+re-pull done, no further rotation possible
                    except Exception:
                        log.exception("SOURCE_ROTATION: wrap-back failed")
                        break

                # Clear sources.db + pull remaining from new source
                import sqlite3 as _sq3
                _sdb = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "sources.db")
                if os.path.exists(_sdb):
                    _db = _sq3.connect(_sdb)
                    _db.execute("DELETE FROM source_items")
                    _db.commit()
                    _db.close()
                    log.info("FRESH_CONTENT_RESET: cleared sources.db, pulling %d more from new source (attempt %d)" % (_remaining, _rot_attempt + 1))
                _more_items = await asyncio.to_thread(sources_mod.pull_pool, _remaining)
                _items = _items + _more_items
                _remaining = videos_to_pull - len(_items)

                if _remaining <= 0:
                    break  # got enough

            # Final notification
            if len(_items) < videos_to_pull:
                try:
                    await update.effective_chat.send_message(
                        f"\u26a0\ufe0f Pulled {len(_items)}/{videos_to_pull} videos total across all sources. {videos_to_pull - len(_items)} accounts will skip this round."
                    )
                except Exception:
                    pass
            else:
                try:
                    await update.effective_chat.send_message(
                        f"\u2705 Pulled {len(_items)}/{videos_to_pull} videos (combined from multiple sources)"
                    )
                except Exception:
                    pass
            if _items:
                try:
                    await update.effective_chat.send_message(
                        f"\u2705 Content reset complete. Pulled {len(_items)} videos from oldest content."
                    )
                except Exception:
                    pass

        # Last resort check: if we got 0 videos across ALL sources
        if len(_items) == 0:
            context.user_data.pop("igcampaign_n", None)
            context.application.bot_data.pop("igcampaign_n", None)
            await pull_status.edit_text(
                f"❌ No content available from any source. "
                f"Add videos to at least one source folder and retry."
            )
            return
        for _item in _items:
            await asyncio.to_thread(videos_mod.add_source_video, _item.local_path)
        pulled_count = len(_items)
        # Cutoff-date fallback notice: pin once when the new-content bucket first empties.
        try:
            _meta = sources_mod.get_last_pull_meta()
            if _meta.get("fallback_triggered") and not sources_mod.is_fallback_notified():
                _notice = await update.effective_chat.send_message(
                    "🔔 *New content pool exhausted.*\n\n"
                    "This iteration was topped up from the pre-cutoff backlog. "
                    "Subsequent `/igcampaign` runs will pull from old content "
                    "until fresh files are added to the source folder.\n\n"
                    "Use `/resetfallback` after uploading new content to re-enable this notice.",
                    parse_mode="Markdown",
                )
                try:
                    await context.bot.pin_chat_message(
                        chat_id=update.effective_chat.id,
                        message_id=_notice.message_id,
                        disable_notification=False,
                    )
                except Exception:
                    log.exception("fallback notice: pin failed")
                sources_mod.mark_fallback_notified()
        except Exception:
            log.exception("fallback notice: check failed")
        await pull_status.edit_text(
            f"✅ Pulled {pulled_count} video(s) from {source_cfg['provider']}."
        )

    context.application.bot_data["collecting"] = True

    if source_cfg and pulled_count:
        # One-command flow: kick off variants + scheduling right away.
        # Any exception surfaces to the user via cmd_igcampaigngo's own
        # error handling.
        await cmd_igcampaigngo(update, context)
        # V4: auto-loop bookkeeping — supports even24 AND bare modes.
        _chat_id = update.effective_chat.id
        _loop_state = loop_mod.get_state()
        if igcampaign_n:
            # /igcampaign N → even24 mode
            if not _loop_state.get("active") or _loop_state.get("mode") != "even24":
                loop_mod.start(N=igcampaign_n, chat_id=_chat_id)
                loop_mod.record_iteration_start()
                await update.message.reply_text(
                    f"🔁 Auto-loop started (even24, N={igcampaign_n}).\n"
                    f"Next campaign auto-starts when this one finishes posting.\n"
                    f"Commands: /stoploop /setn M /loopstatus"
                )
            elif _loop_state.get("N") != igcampaign_n:
                loop_mod.set_n(igcampaign_n)
                await update.message.reply_text(
                    f"🔁 Loop N updated: {_loop_state['N']} → {igcampaign_n}."
                )
        else:
            # bare /igcampaign → bare mode (3 videos, 2 posts/acc, windows)
            if not _loop_state.get("active") or _loop_state.get("mode") != "bare":
                loop_mod.start_bare(chat_id=_chat_id)
                loop_mod.record_iteration_start()
                await update.message.reply_text(
                    f"🔁 Auto-loop started (bare mode).\n"
                    f"3 videos, 2 posts/account, windows 9-12 & 14-18 NY.\n"
                    f"Next campaign auto-starts when this one finishes posting.\n"
                    f"Commands: /stoploop /loopstatus"
                )
        return

    n = len(videos_mod.list_sources())
    header = ""
    if igcampaign_n:
        header = f"📅 Even-24h mode: {igcampaign_n} posts/account, spacing = {24/igcampaign_n:.2f}h.\n\n"
    await update.message.reply_text(
        f"{header}📥 Send videos one at a time.\n"
        f"Already collected: {n}\n\n"
        f"When done, use /igcampaigngo."
    )


async def handle_campaign_video(update: Update, context: ContextTypes.DEFAULT_TYPE,
                                media):
    """Download a video sent during collection mode."""
    msg = update.message
    status = await msg.reply_text("📥 Downloading...")

    tmpdir = tempfile.mkdtemp(prefix="reelshift_dl_")
    raw_path = os.path.join(tmpdir, "input.mp4")
    try:
        tg_file = await media.get_file()
        await tg_file.download_to_drive(raw_path)
    except Exception as e:
        await status.edit_text(f"❌ Download failed: {e}")
        return

    try:
        new_path = videos_mod.add_source_video(raw_path)
    finally:
        try:
            os.rmdir(tmpdir)
        except Exception:
            pass

    n = len(videos_mod.list_sources())
    await status.edit_text(
        f"✅ Video {n} added!\nSend more or /igcampaigngo to start the campaign."
    )


@admin_only
async def cmd_igcampaigngo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Trigger variant generation."""
    sources = videos_mod.list_sources()
    accs = accounts_mod.list_accounts()
    bot_cfg = context.application.bot_data.get("bot_config", {})
    # NEW: /igcampaign N override — variant count matches scheduled slots
    igcampaign_n_override = context.user_data.get("igcampaign_n")
    if igcampaign_n_override:
        default_ppa = igcampaign_n_override
    else:
        default_ppa = len(bot_cfg.get("windows", []))

    if not sources:
        await update.message.reply_text("❌ No videos collected. /igcampaign first.")
        return
    if not accs:
        await update.message.reply_text("❌ No accounts. /igadd first.")
        return
    if default_ppa < 1:
        await update.message.reply_text("❌ No windows configured in bot.json.")
        return

    # Per-account PPA override: if any account has `ppa` field, pass a list
    # to scheduler.build_queue; otherwise pass int (legacy path).
    _per_account_ppa_list = [acc.get("ppa") for acc in accs]
    if any(_per_account_ppa_list):
        ppa = [(p or default_ppa) for p in _per_account_ppa_list]
        ppa_summary = f"per-account (max={max(ppa)}, default={default_ppa})"
    else:
        ppa = default_ppa
        ppa_summary = str(default_ppa)

    state = sched_mod.load_state() or {}
    if state.get("queue"):
        await update.message.reply_text(
            "⚠️ Queue already exists. Use /igqueueclear to start fresh."
        )
        return

    context.application.bot_data["collecting"] = False
    queue = sched_mod.build_queue(accs, len(sources), ppa)
    total = len(queue)

    state = {
        "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "ppa": ppa if isinstance(ppa, int) else default_ppa,
        "sources": sources,
        "queue": queue,
        "schedule_set": False,
    }
    sched_mod.save_state(state)

    await update.message.reply_text(
        f"⚙️ *Pre-processing {total} unique variants...*\n\n"
        f"Videos: *{len(sources)}*\n"
        f"Accounts: *{len(accs)}*\n"
        f"Posts per account: *{ppa_summary}*\n\n"
        f"I'll notify you as variants are processed.",
        
    )

    chat_id = update.effective_chat.id
    asyncio.create_task(_run_variant_generation(context.application, chat_id))


async def _run_variant_generation(app, chat_id):
    """Generate variants in background, posting progress to chat_id."""
    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        return

    queue = state["queue"]
    sources = state["sources"]
    total = len(queue)
    done = 0
    failures = 0
    last_progress_at = 0

    for idx, item in enumerate(queue):
        if item["status"] != "pending":
            done += 1
            continue
        try:
            src = sources[item["video_idx"]]
            url, key = await asyncio.to_thread(
                videos_mod.make_variant_and_upload, src,
                tempfile.gettempdir()
            )
            item["variant_url"] = url
            item["variant_r2_key"] = key
            item["status"] = "variant_ready"
            done += 1
        except Exception as e:
            log.exception("Variant generation failed")
            item["status"] = "failed"
            item["error"] = f"variant: {e}"
            failures += 1

        # Persist state every iteration (resume-safe)
        sched_mod.save_state(state)

        # Progress message every 10 done OR at completion
        if done - last_progress_at >= 10 or (done + failures) == total:
            try:
                await app.bot.send_message(
                    chat_id,
                    f"Processed *{done}/{total}* variants" +
                    (f" • {failures} failed" if failures else "")
                    , 
                )
            except Exception:
                pass
            last_progress_at = done

    # Final message + auto-schedule branch (even-24h if N was set)
    _n = app.bot_data.pop("igcampaign_n", None)
    try:
        if failures == 0:
            if _n:
                await app.bot.send_message(
                    chat_id,
                    f"✅ All {total} variants ready. Auto-scheduling ({_n} posts/account across 24h)..."
                )
            else:
                await app.bot.send_message(
                    chat_id,
                    f"✅ All {total} variants ready.\n\nRun /igschedule to set times."
                )
        else:
            if _n:
                await app.bot.send_message(
                    chat_id,
                    f"⚠️ Done: {done} ready, {failures} failed. Auto-scheduling the ready items ({_n} posts/account across 24h)..."
                )
            else:
                await app.bot.send_message(
                    chat_id,
                    f"⚠️ Done: {done} ready, {failures} failed.\n"
                    f"Run /igschedule to schedule the {done} ready items."
                )
    except Exception:
        pass

    if _n:
        try:
            await _auto_schedule_even24(app, chat_id, _n)
        except Exception as e:
            log.exception("Auto-schedule failed")
            try:
                await app.bot.send_message(chat_id, f"❌ Auto-schedule error: {e}\n\nFall back to /igschedule.")
            except Exception:
                pass
    elif loop_mod.is_active() and loop_mod.get_state().get("mode") == "bare":
        # V4: bare-mode auto-loop → auto-schedule with 9-12 / 14-18 windows
        try:
            await _auto_schedule_windows(app, chat_id)
        except Exception as e:
            log.exception("Bare-loop auto-schedule failed")
            try:
                await app.bot.send_message(chat_id, f"❌ Bare-loop auto-schedule error: {e}\n\nFall back to /igschedule.")
            except Exception:
                pass


# ---------------- schedule ----------------

@admin_only
async def cmd_igschedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Prompt for posting times."""
    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        await update.message.reply_text(
            "❌ No campaign queue. Run /igcampaign + /igcampaigngo first."
        )
        return

    if state.get("schedule_set"):
        await update.message.reply_text(
            "⚠️ Schedule already set for today's queue.\n"
            "Use /igqueueclear to wipe and restart."
        )
        return

    bot_cfg = context.application.bot_data.get("bot_config", {})
    ppa = state.get("ppa", len(bot_cfg.get("windows", [])))
    default_tz = bot_cfg.get("timezone", "UTC")
    default_times = " ".join(
        f"{w['start']}-{w['end']}" for w in bot_cfg.get("windows", [])[:ppa]
    )

    # NEW: even-24h auto-schedule if N was set on /igcampaign
    _n = context.user_data.pop("igcampaign_n", None)
    context.application.bot_data.pop("igcampaign_n", None)  # keep both stores in sync
    if _n:
        await _auto_schedule_even24(context.application, update.effective_chat.id, _n)
        return
    context.user_data["awaiting_schedule"] = True
    await update.message.reply_text(
        f"📅 Send times and timezone:\n\n"
        f"*Example: {default_times} {default_tz.split('/')[-1] if '/' in default_tz else default_tz}*\n\n"
        f"Need *{ppa}* time(s) (one per posting window).\n"
        f"Timezones: EST, CST, MST, PST, GMT, UTC, EAT, CET, IST, JST\n\n"
        f"/cancel to abort.",
        
    )


async def _auto_schedule_even24(app, chat_id, num_posts: int):
    """
    Auto-schedule variants across 24h from now, N posts per account,
    per-account random 0-60min offset. Skips the VA time prompt entirely.
    Callable from background tasks (only needs app + chat_id, not update/context).
    """
    import datetime as _dt

    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        await app.bot.send_message(chat_id, "❌ Queue disappeared before scheduling.")
        return

    bot_cfg = app.bot_data.get("bot_config", {})
    tz = sched_mod.resolve_timezone(bot_cfg.get("timezone", "UTC"))
    start_at = _dt.datetime.now(tz)

    accounts_list = accounts_mod.list_accounts()
    # Per-account PPA override: if any account has `ppa` field, pass a list
    # to assign_post_times_even so each account spaces its own posts at
    # 24/account_ppa hours apart. Otherwise pass int (legacy behavior).
    _per_account = [acc.get("ppa") for acc in accounts_list]
    if any(_per_account):
        num_posts_for_schedule = [(p or num_posts) for p in _per_account]
    else:
        num_posts_for_schedule = num_posts
    times_by_post = sched_mod.assign_post_times_even(
        accounts_list, num_posts=num_posts_for_schedule, tz=tz, start_at=start_at,
    )

    scheduler_inst = app.bot_data["sched"]
    earliest = None
    latest = None
    scheduled_count = 0
    for queue_idx, item in enumerate(state["queue"]):
        if item["status"] not in ("variant_ready", "scheduled"):
            continue
        pn = item.get("post_num")
        acc = item.get("account")
        if pn not in times_by_post or acc not in times_by_post[pn]:
            continue
        run_at = times_by_post[pn][acc]
        state["queue"][queue_idx]["scheduled_at"] = run_at.isoformat()
        state["queue"][queue_idx]["status"] = "scheduled"
        scheduler_inst.schedule_item(queue_idx, run_at)
        scheduled_count += 1
        if earliest is None or run_at < earliest:
            earliest = run_at
        if latest is None or run_at > latest:
            latest = run_at

    state["schedule_set"] = True
    state["schedule_mode"] = "even24"
    sched_mod.save_state(state)

    _stagger = os.environ.get("SOURCES_STAGGER_MIN", "5")
    _num_accs_sched = len(accounts_list)
    msg = f"✅ *Even-24h scheduled!*\n"
    msg += f"\nPosts per account: {num_posts}"
    msg += f"\nSpacing: {24/max(num_posts,1):.2f}h per account (Option C: spans full 24h)"
    msg += f"\nStagger: {_stagger}min between accounts ({_num_accs_sched} accounts → {_num_accs_sched * int(_stagger)}min total spread)"
    msg += f"\nQueue items scheduled: {scheduled_count}"
    if earliest and latest:
        msg += f"\n\nFirst post: {earliest.strftime('%H:%M %Z')}"
        msg += f"\nLast post: {latest.strftime('%H:%M %Z')}"
    try:
        await app.bot.send_message(chat_id, msg, parse_mode="Markdown")
    except Exception:
        await app.bot.send_message(chat_id, msg)



async def _auto_schedule_windows(app, chat_id):
    """
    Auto-schedule variants using hardcoded 9-12 and 14-18 NY-time windows.
    Used by bare-mode auto-loop.
    Callable from background tasks (only needs app + chat_id).
    """
    import datetime as _dt

    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        await app.bot.send_message(chat_id, "❌ Queue disappeared before scheduling.")
        return

    bot_cfg = app.bot_data.get("bot_config", {})
    tz = sched_mod.resolve_timezone(bot_cfg.get("timezone", "America/New_York"))

    # Windows: read from bot.json if present, else fallback to 9-12 / 14-18.
    _cfg_windows = bot_cfg.get("windows") or []
    if _cfg_windows:
        windows = []
        for _w in _cfg_windows:
            _sh, _sm = (int(_x) for _x in str(_w["start"]).split(":"))
            _eh, _em = (int(_x) for _x in str(_w["end"]).split(":"))
            windows.append(((_sh, _sm), (_eh, _em)))
    else:
        windows = [((9, 0), (12, 0)), ((14, 0), (18, 0))]

    # Group queue items by post_num (same shape as manual /igschedule flow)
    by_post_num = {}
    for i, item in enumerate(state["queue"]):
        if item["status"] not in ("variant_ready", "scheduled"):
            continue
        by_post_num.setdefault(item["post_num"], []).append(i)

    if not by_post_num:
        await app.bot.send_message(chat_id, "❌ No variants ready to schedule.")
        return

    schedule_times = sched_mod.assign_post_times(
        max((len(v) for v in by_post_num.values()), default=0),
        windows, tz, jitter_minutes=20,
    )

    scheduler_inst = app.bot_data["sched"]
    earliest = None
    latest = None
    scheduled_count = 0
    for post_num, item_indices in by_post_num.items():
        if post_num not in schedule_times:
            continue
        for slot, queue_idx in enumerate(item_indices):
            if slot >= len(schedule_times[post_num]):
                continue
            run_at = schedule_times[post_num][slot]
            state["queue"][queue_idx]["scheduled_at"] = run_at.isoformat()
            state["queue"][queue_idx]["status"] = "scheduled"
            scheduler_inst.schedule_item(queue_idx, run_at)
            scheduled_count += 1
            if earliest is None or run_at < earliest:
                earliest = run_at
            if latest is None or run_at > latest:
                latest = run_at

    state["schedule_set"] = True
    state["schedule_mode"] = "windows"
    sched_mod.save_state(state)

    msg = "✅ *Windows scheduled!*\n"
    msg += "\nWindows: 09:00-12:00 and 14:00-18:00 NY (±20min jitter)"
    msg += f"\nQueue items scheduled: {scheduled_count}"
    if earliest and latest:
        msg += f"\n\nFirst post: {earliest.strftime('%H:%M %Z')}"
        msg += f"\nLast post: {latest.strftime('%H:%M %Z')}"
    try:
        await app.bot.send_message(chat_id, msg, parse_mode="Markdown")
    except Exception:
        await app.bot.send_message(chat_id, msg)


async def cmd_igforceschedule(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """RESCUE: force even-24h scheduling on current queue.
    Usage: /igforceschedule [N]  — defaults to state's ppa if omitted."""
    # inline admin check (no decorator, keep simple)
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("⛔ Not authorized.")
        return
    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        await update.message.reply_text("❌ No queue to schedule.")
        return
    if state.get("schedule_set"):
        await update.message.reply_text("⚠️ Schedule already set. /igqueueclear first.")
        return
    _arg = update.message.text.partition(" ")[2].strip()
    if _arg:
        try:
            n = int(_arg)
        except ValueError:
            await update.message.reply_text(f"❌ Bad N: {_arg!r}. Use /igforceschedule or /igforceschedule <int>.")
            return
    else:
        n = state.get("ppa")
        if not n:
            await update.message.reply_text("❌ No N in state. Pass explicitly: /igforceschedule <int>.")
            return
    if n < 1 or n > 100:
        await update.message.reply_text(f"❌ N must be 1..100, got {n}")
        return
    await _auto_schedule_even24(context.application, update.effective_chat.id, n)



async def cmd_addlink(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Download videos from a Dropbox or Google Drive shared link (file or folder)."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    url = update.message.text.partition(" ")[2].strip()
    if not url:
        await update.message.reply_text(
            "Usage: /addlink <url>\n\n"
            "Supports:\n"
            "- Dropbox file or folder (public share link)\n"
            "- Google Drive file or folder (public share link)"
        )
        return
    dl = context.application.bot_data.get("link_downloader")
    if dl is None:
        await update.message.reply_text("Link downloader not initialized.")
        return
    try:
        provider, kind, _ = dl.detect(url)
    except ValueError as e:
        await update.message.reply_text(f"URL error: {e}")
        return
    await update.message.reply_text(f"Downloading from {provider} ({kind})...")
    tmp_dir = tempfile.mkdtemp(prefix="addlink_")
    added = 0
    skipped = 0
    errors = 0
    error_msgs = []
    def _do_download():
        return list(dl.download(url, tmp_dir))
    try:
        items = await asyncio.to_thread(_do_download)
    except Exception as e:
        await update.message.reply_text(f"Download failed: {e}")
        return
    for item in items:
        if item["status"] == "skipped":
            skipped += 1
        elif item["status"] == "error":
            errors += 1
            error_msgs.append(f"{item.get('name','?')}: {item.get('error','?')}")
        elif item["status"] == "ok":
            try:
                await asyncio.to_thread(videos_mod.add_source_video, item["path"])
                dl.mark_used(item["source_id"], item["name"])
                added += 1
                try:
                    os.remove(item["path"])
                except Exception:
                    pass
            except Exception as e:
                errors += 1
                error_msgs.append(f"{item['name']}: add_source: {e}")
    try:
        os.rmdir(tmp_dir)
    except Exception:
        pass
    msg = f"Added: {added} video(s) to source pool."
    if skipped:
        msg += f"\nSkipped (already used): {skipped}"
    if errors:
        msg += f"\nErrors: {errors}"
        if error_msgs:
            msg += "\n\n" + "\n".join(error_msgs[:5])
    total_pool = len(videos_mod.list_sources())
    msg += f"\n\nPool total: {total_pool}"
    await update.message.reply_text(msg)




async def cmd_postnowigtest(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """TEST: Post a video via IG Login using a direct public MP4 URL.
    Usage: /postnowigtest <video_url> [caption]
    Posts to the first connected IG Login account."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    ig = context.application.bot_data.get("iglogin")
    if ig is None:
        await update.message.reply_text("IG Login OAuth not configured.")
        return
    tokens = ig.list_tokens()
    if not tokens:
        await update.message.reply_text("No IG Login accounts. Use /igconnect first.")
        return
    args_str = update.message.text.partition(" ")[2].strip()
    if not args_str:
        await update.message.reply_text(
            "Usage: /postnowigtest <video_url> [caption]\n\n"
            "URL must be a public MP4 (Instagram fetches it)."
        )
        return
    parts = args_str.split(" ", 1)
    video_url = parts[0]
    caption = parts[1] if len(parts) > 1 else ""
    target = tokens[0]
    user_id = target["user_id"]
    username = target.get("username", user_id)
    target_kind = target.get("kind", "classic")
    await update.message.reply_text(
        f"Posting via IG Login ({target_kind}) to @{username}...\n\n"
        f"Video: {video_url}\n"
        f"Caption: {caption if caption else '(none)'}\n\n"
        f"This takes 30-60s (Instagram processes the video)."
    )
    def _do_post():
        if target_kind == "unified":
            return ig.publish_reel_unified(user_id, video_url, caption=caption)
        return ig.publish_reel(user_id, video_url, caption=caption)
    try:
        media_id = await asyncio.to_thread(_do_post)
    except Exception as e:
        await update.message.reply_text(f"Post failed: {e}")
        return
    await update.message.reply_text(
        f"POSTED!\n\nMedia ID: {media_id}\nView: https://instagram.com/{username}"
    )



async def cmd_igrefresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually trigger IG Login token refresh (any token within 15 days of expiry)."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    ig = context.application.bot_data.get("iglogin")
    if ig is None:
        await update.message.reply_text("IG Login not configured.")
        return
    await update.message.reply_text("Checking tokens for refresh (within 15 days of expiry)...")
    try:
        results = await asyncio.to_thread(ig.refresh_all)
    except Exception as e:
        await update.message.reply_text(f"Refresh error: {e}")
        return
    if not results:
        await update.message.reply_text("No tokens need refresh right now.")
        return
    ok = sum(1 for r in results if r.get("status") == "ok")
    err = sum(1 for r in results if r.get("status") == "error")
    lines = [f"Refresh complete: {ok} ok, {err} errors\n"]
    for r in results:
        icon = "OK" if r.get("status") == "ok" else "FAIL"
        line = f"[{icon}] @{r.get('username', '?')}"
        if r.get("status") == "error":
            line += f" - {r.get('error', '?')}"
        lines.append(line)
    await update.message.reply_text("\n".join(lines))


def _redact(s):
    import re as _re
    s = str(s)
    s = _re.sub(r"[A-Za-z0-9_-]{32,}", "<redacted>", s)
    return s[:300]


def _active_ig_client(application):
    """Reconstruct the IGLoginClient for the currently-active Instagram app
    (INSTAGRAM_APPS[igconnect_app_idx]), including config_id if present.

    Returns (client, is_unified). Falls back to (startup_iglogin, False) when
    INSTAGRAM_APPS is unset or reconstruction fails. Used by /igauth and the CF
    OAuth poller so a unified code is exchanged with the unified app's credentials.
    """
    _apps_json = os.environ.get("INSTAGRAM_APPS", "").strip()
    if not _apps_json:
        return application.bot_data.get("iglogin"), False
    try:
        _apps = json.loads(_apps_json)
        _idx = application.bot_data.get("igconnect_app_idx", 0)
        if _idx < 0 or _idx >= len(_apps):
            _idx = 0
        _app = _apps[_idx]
        _tokens_path = os.path.join(
            os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json")
        _client = iglogin_mod.IGLoginClient(
            app_id=str(_app.get("id", "")),
            app_secret=_app.get("secret", ""),
            redirect_uri=os.environ.get("INSTAGRAM_REDIRECT_URI", ""),
            tokens_path=_tokens_path,
            config_id=_app.get("config_id", "") or os.environ.get("META_CONFIG_ID", ""),
        )
        return _client, _client.is_unified
    except Exception as e:
        log.exception(f"_active_ig_client: reconstruction failed, using startup client: {e}")
        return application.bot_data.get("iglogin"), False


@admin_only
async def cmd_tiktokconnect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Generate a TikTok OAuth URL via the oauth-relay. Owner taps link, authorizes;
    the relay poller auto-exchanges the code and links the account by username."""
    _tt = context.application.bot_data.get("tiktok")
    if _tt is None:
        await update.message.reply_text(
            "TikTok not configured for this bot.\n\n"
            "Set TIKTOK_CLIENT_KEY, TIKTOK_CLIENT_SECRET, TIKTOK_REDIRECT_URI in .env."
        )
        return
    _relay_bot = os.environ.get("OAUTH_BOT_ID", "").strip()
    _relay_secret = os.environ.get("OAUTH_POLL_SECRET", "").strip()
    if not (_relay_bot and _relay_secret):
        await update.message.reply_text(
            "TikTok connect requires the oauth-relay (OAUTH_BOT_ID + OAUTH_POLL_SECRET)."
        )
        return
    state = tiktok_mod.build_relay_state(_relay_bot, "t", _relay_secret)
    _pending = context.application.bot_data.setdefault("pending_oauth", {})
    _now = time.time()
    for _k in list(_pending):
        if _now - _pending[_k].get("ts", 0) > 1200:
            _pending.pop(_k, None)
    _pending[state] = {"flow": "tiktok", "ts": _now}
    url = _tt.build_authorize_url(state=state)
    msg = (
        "*TikTok OAuth link*\n\n"
        "Send this to the TikTok account owner (Business/Creator account). They must:\n"
        "1. Tap the link\n"
        "2. Log in to their TikTok account\n"
        "3. Tap *Authorize*\n"
        "4. The relay auto-exchanges the code; you'll get a confirmation here.\n\n"
        "The TikTok account links to the IG account with the same username, so each "
        "scheduled post goes to both IG and TikTok.\n\n"
        f"[Authorize on TikTok]({url})\n\nRaw URL:\n`{url}`"
    )
    await update.message.reply_text(msg, disable_web_page_preview=True)


@admin_only
async def cmd_tiktokstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List stored TikTok accounts + their link status."""
    _tt = context.application.bot_data.get("tiktok")
    if _tt is None:
        await update.message.reply_text("TikTok not configured.")
        return
    tokens = _tt.list_tokens()
    if not tokens:
        await update.message.reply_text("No TikTok accounts connected. Use /tiktokconnect.")
        return
    lines = [f"TikTok accounts ({len(tokens)}):"]
    for t in tokens:
        oid = t.get("open_id", "?")
        un = t.get("username", "?")
        exp = (t.get("expires_at") or "?")[:10]
        lines.append(f"  @{un} (open_id {oid}) exp={exp}")
    await update.message.reply_text("\n".join(lines))


@admin_only
async def cmd_postnowtiktok(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Test post a video to TikTok. Usage: /postnowtiktok <video_url> <open_id> [caption]."""
    _tt = context.application.bot_data.get("tiktok")
    if _tt is None:
        await update.message.reply_text("TikTok not configured.")
        return
    args = (update.message.text or "").split()
    if len(args) < 3:
        await update.message.reply_text("Usage: /postnowtiktok <video_url> <open_id> [caption...]")
        return
    video_url = args[1]
    open_id = args[2]
    caption = " ".join(args[3:]) if len(args) > 3 else ""
    await update.message.reply_text(f"Posting to TikTok open_id {open_id}...")
    try:
        pid = await asyncio.to_thread(
            _tt.publish_video, open_id, video_url, caption, None, 5, 72, None, None)
        await update.message.reply_text(f"TikTok post SUCCESS: {pid}")
    except Exception as e:
        await update.message.reply_text(f"TikTok post failed: {e}")


async def cmd_igconnect(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Generate an Instagram OAuth URL. Owner taps link, authorizes, gets a code."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return

    # Multi-app support: if INSTAGRAM_APPS env var is set (JSON list of {id, secret} pairs),
    # use the active app (tracked in bot_data["igconnect_app_idx"]).
    # Falls back to the single INSTAGRAM_APP_ID/SECRET if not configured.
    _apps_json = os.environ.get("INSTAGRAM_APPS", "").strip()
    _active_ig = context.application.bot_data.get("iglogin")
    _is_unified_connect = False
    if _apps_json:
        try:
            _apps = json.loads(_apps_json)
            _app_idx = context.application.bot_data.get("igconnect_app_idx", 0)
            if _app_idx < 0 or _app_idx >= len(_apps):
                _app_idx = 0
            _active_app = _apps[_app_idx]
            _app_id = str(_active_app.get("id", ""))
            _app_secret = _active_app.get("secret", "")
            _config_id = _active_app.get("config_id", "") or os.environ.get("META_CONFIG_ID", "")
            _redirect = os.environ.get("INSTAGRAM_REDIRECT_URI", "")
            _poll_secret = os.environ.get("CF_OAUTH_POLL_SECRET", "")
            _tokens_path = os.path.join(
                os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json"
            )
            _active_ig = iglogin_mod.IGLoginClient(
                app_id=_app_id,
                app_secret=_app_secret,
                redirect_uri=_redirect,
                tokens_path=_tokens_path,
                config_id=_config_id,
            )
            _is_unified_connect = _active_ig.is_unified
            log.info(f"cmd_igconnect: using INSTAGRAM_APPS[{_app_idx}] (app_id={_app_id}, unified={_is_unified_connect})")
        except Exception as e:
            log.exception(f"cmd_igconnect: multi-app setup failed, falling back to default: {e}")

    if _active_ig is None:
        await update.message.reply_text(
            "IG Login OAuth not configured for this bot.\n\n"
            "Set INSTAGRAM_APP_ID, INSTAGRAM_APP_SECRET, INSTAGRAM_REDIRECT_URI in .env."
        )
        return
    # State: identifies this connect attempt so the CF poller can route the
    # returned code to the right exchange and reject unknown states.
    # Unified flow => "u.<rand>" prefix (poller branches on it). Classic flow
    # keeps the user-provided state if any (backwards compatible), else none.
    import secrets as _secrets, time as _time
    _relay_url = os.environ.get("OAUTH_RELAY_URL", "").strip().rstrip("/")
    _relay_bot = os.environ.get("OAUTH_BOT_ID", "").strip()
    _relay_secret = os.environ.get("OAUTH_POLL_SECRET", "").strip()
    _legacy_cf = os.environ.get("OAUTH_RELAY_LEGACY_CF", "").strip().lower() in ("1", "true", "yes", "on")
    _relay_mode = bool(_relay_url and _relay_bot and _relay_secret and not _legacy_cf)
    if _relay_mode:
        _flow = "u" if _is_unified_connect else "c"
        state = iglogin_mod.build_relay_state(_relay_bot, _flow, _relay_secret)
        _pending = context.application.bot_data.setdefault("pending_oauth", {})
        _app_idx_for_state = context.application.bot_data.get("igconnect_app_idx", 0)
        _now = _time.time()
        for _k in list(_pending):
            if _now - _pending[_k].get("ts", 0) > 1200:
                _pending.pop(_k, None)
        _pending[state] = {"flow": ("unified" if _is_unified_connect else "classic"), "app_idx": _app_idx_for_state, "ts": _now}
        if _is_unified_connect:
            url = _active_ig.build_authorize_url_unified(state=state)
        else:
            url = _active_ig.build_authorize_url(state=state)
    elif _is_unified_connect:
        state = "u." + _secrets.token_urlsafe(16)
        _pending = context.application.bot_data.setdefault("pending_oauth", {})
        _app_idx_for_state = context.application.bot_data.get("igconnect_app_idx", 0)
        # Expire stale pending entries (>20 min old) to keep the dict small.
        _now = _time.time()
        for _k in list(_pending):
            if _now - _pending[_k].get("ts", 0) > 1200:
                _pending.pop(_k, None)
        _pending[state] = {"flow": "unified", "app_idx": _app_idx_for_state, "ts": _now}
        url = _active_ig.build_authorize_url_unified(state=state)
    else:
        state = update.message.text.partition(" ")[2].strip()
        url = _active_ig.build_authorize_url(state=state)
    msg = (
        "*Instagram OAuth link*\n\n"
        "Send this link to the IG account owner. They must:\n"
        "1. Tap the link\n"
        "2. Log in to the IG account (in their browser)\n"
        "3. Tap *Allow*\n"
        "4. Copy the code shown on the next page\n"
        "5. Send back to you\n\n"
        "Then run: `/igauth <code>` in this bot to save the token.\n\n"
        f"[Authorize on Instagram]({url})\n\n"
        f"Raw URL:\n`{url}`"
    )
    # Start (or extend) the CF OAuth poller for 15 min if configured
    _poll_task = context.application.bot_data.get("_cf_oauth_poll_task")
    if _poll_task is not None and hasattr(context.application, "job_queue") and context.application.job_queue is not None:
        import time as _time
        _duration_sec = 15 * 60
        context.application.bot_data["cf_poller_stop_at"] = _time.time() + _duration_sec
        if context.application.bot_data.get("cf_poller_job") is None:
            _job = context.application.job_queue.run_repeating(
                _poll_task,
                interval=20,
                first=5,
                name="cf_oauth_poll_active",
            )
            context.application.bot_data["cf_poller_job"] = _job
            msg += f"\n\nCF poller: STARTED for 15 min (polls every 20s, auto-stops after)."
        else:
            msg += f"\n\nCF poller: extended for another 15 min."
    await update.message.reply_text(msg, disable_web_page_preview=True)


def _save_poller_pause(context, paused):
    context.application.bot_data["relay_poller_paused"] = paused
    _st = context.application.bot_data.setdefault("relay_poller_state", {})
    _st["paused"] = paused
    _p = context.application.bot_data.get("relay_poller_path")
    if _p:
        try:
            import json as _json
            with open(_p, "w") as _f:
                _json.dump(_st, _f)
        except Exception:
            pass


async def cmd_igconnectstop(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Pause the OAuth poller (relay always-on or legacy CF on-demand)."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    _save_poller_pause(context, True)
    job = context.application.bot_data.pop("cf_poller_job", None)
    context.application.bot_data.pop("cf_poller_stop_at", None)
    if job:
        try:
            job.schedule_removal()
        except Exception:
            pass
    if context.application.bot_data.get("_relay_poll_tick") is not None:
        await update.message.reply_text("OAuth poller: PAUSED (always-on relay). Use /igconnectstart to resume.")
    elif job:
        await update.message.reply_text("CF OAuth poller stopped.")
    else:
        await update.message.reply_text("OAuth poller was not running.")


async def cmd_igconnectstart(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Resume the OAuth poller."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    _save_poller_pause(context, False)
    _tick = context.application.bot_data.get("_relay_poll_tick")
    if _tick is not None and hasattr(context.application, "job_queue") and context.application.job_queue is not None:
        try:
            _names = {_j.name for _j in context.application.job_queue.jobs()}
        except Exception:
            _names = set()
        if "relay_poll" not in _names:
            try:
                _iv = float(os.environ.get("OAUTH_POLL_INTERVAL", "5") or 5)
            except Exception:
                _iv = 5.0
            context.application.job_queue.run_repeating(_tick, interval=_iv, first=1, name="relay_poll")
        await update.message.reply_text("OAuth poller: RESUMED.")
    else:
        await update.message.reply_text("OAuth poller resumed.")


async def cmd_igconnectstatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show OAuth poller status (relay always-on or legacy CF)."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    _st = context.application.bot_data.get("relay_status")
    if _st is not None:
        import datetime as _dt
        def _fmt(_t):
            try:
                return _dt.datetime.fromtimestamp(_t).strftime("%Y-%m-%d %H:%M:%S") if _t else "never"
            except Exception:
                return "never"
        _paused = context.application.bot_data.get("relay_poller_paused")
        _lines = [
            "OAuth poller: " + ("PAUSED" if _paused else "RUNNING (always-on relay)"),
            "Last poll: " + _fmt(_st.get("last_poll")),
            "Last success: " + _fmt(_st.get("last_success")),
            "Last error: " + (_st.get("last_error") or "none"),
            "Pending: " + str(_st.get("pending", 0)),
        ]
        if _st.get("backoff"):
            _lines.append("Backoff: " + str(_st["backoff"]) + "s")
        await update.message.reply_text("\n".join(_lines))
        return
    poll_task = context.application.bot_data.get("_cf_oauth_poll_task")
    if not poll_task:
        await update.message.reply_text("OAuth polling not configured for this bot.")
        return
    job = context.application.bot_data.get("cf_poller_job")
    if not job:
        await update.message.reply_text("CF OAuth poller: NOT running. Use /igconnect to start.")
        return
    import time as _time
    stop_at = context.application.bot_data.get("cf_poller_stop_at", 0)
    remaining = max(0, int(stop_at - _time.time()))
    await update.message.reply_text("CF OAuth poller: RUNNING\nTime remaining: " + str(remaining // 60) + "m " + str(remaining % 60) + "s")


async def cmd_igauth(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Exchange an authorization code for a long-lived token, store per account."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    ig = context.application.bot_data.get("iglogin")
    if ig is None:
        await update.message.reply_text("IG Login OAuth not configured for this bot.")
        return
    code = update.message.text.partition(" ")[2].strip()
    if not code:
        await update.message.reply_text("Usage: /igauth <code>\n\nGet the code by running /igconnect first.")
        return
    await update.message.reply_text("Exchanging code for token...")
    # Use the ACTIVE app's client (unified if /igswitchapp pointed at a config_id app).
    _ig_client, _is_unified = _active_ig_client(context.application)
    if _ig_client is None:
        await update.message.reply_text("IG Login OAuth not configured for this bot.")
        return
    try:
        if _is_unified:
            records = await asyncio.to_thread(_ig_client.exchange_code_unified, code)
            _lines = [f"*Unified Login connected ({len(records)} account(s))*"]
            for _r in records:
                _lines.append(f"- @{_r.get('username','?')} (uid `{_r.get('user_id','?')}`)")
                try:
                    _cfg = {"model_name": _r.get("username"), "ig_user_id": _r.get("user_id"), "share_to_feed": True}
                    accounts_mod.add_account(json.dumps(_cfg))
                    _lines.append("  auto-added to bot accounts.")
                except Exception as _e:
                    _lines.append(f"  (account add note: {_e})")
            await update.message.reply_text("\n".join(_lines))
        else:
            record = await asyncio.to_thread(_ig_client.exchange_code, code)
            msg = (
                "*IG Login connected*\n\n"
                f"Username: @{record.get('username', '?')}\n"
                f"User ID: `{record.get('user_id', '?')}`\n"
                f"Expires: {record.get('expires_at', '?')[:10]}\n"
                f"Token: `{record.get('access_token', '')[:20]}...` (truncated)"
            )
            await update.message.reply_text(msg)
    except Exception as e:
        await update.message.reply_text(f"Exchange failed: {e}")
        return


async def cmd_iglogintokens(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all stored IG Login tokens with expiry."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    ig = context.application.bot_data.get("iglogin")
    if ig is None:
        await update.message.reply_text("IG Login OAuth not configured for this bot.")
        return
    tokens = ig.list_tokens()
    if not tokens:
        await update.message.reply_text("No IG Login tokens stored yet. Use /igconnect to add one.")
        return
    lines = [f"*IG Login tokens ({len(tokens)})*\n"]
    for t in tokens:
        lines.append(f"- @{t.get('username','?')} (uid `{t.get('user_id','?')}`), exp {t.get('expires_at','?')[:10]}")
    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")



async def cmd_igswitchapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Switch the active Instagram app for /igconnect. Usage: /igswitchapp [index]"""
    _apps_json = os.environ.get("INSTAGRAM_APPS", "").strip()
    if not _apps_json:
        await update.message.reply_text(
            "Multi-app not configured. Set INSTAGRAM_APPS env var "
            "(JSON array of [{\"id\": \"...\", \"secret\": \"...\"}])."
        )
        return
    try:
        _apps = json.loads(_apps_json)
    except Exception as e:
        await update.message.reply_text(f"INSTAGRAM_APPS parse error: {e}")
        return

    args = update.message.text.partition(" ")[2].strip().split()
    if args and args[0].isdigit():
        _new_idx = int(args[0])
        if _new_idx < 0 or _new_idx >= len(_apps):
            await update.message.reply_text(f"Index out of range. Valid: 0..{len(_apps)-1}")
            return
        context.application.bot_data["igconnect_app_idx"] = _new_idx
    else:
        # Rotate to next
        _cur = context.application.bot_data.get("igconnect_app_idx", 0)
        _new_idx = (_cur + 1) % len(_apps)
        context.application.bot_data["igconnect_app_idx"] = _new_idx

    _app = _apps[_new_idx]
    _app_id = str(_app.get("id", "?"))
    await update.message.reply_text(
        f"✅ Active Instagram app switched to #{_new_idx} (app_id={_app_id}).\n"
        f"Next /igconnect will use this app.\n"
        f"Total apps configured: {len(_apps)}"
    )


async def cmd_igshowapp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the active Instagram app + all configured apps."""
    _apps_json = os.environ.get("INSTAGRAM_APPS", "").strip()
    _cur_idx = context.application.bot_data.get("igconnect_app_idx", 0)
    _default_id = os.environ.get("INSTAGRAM_APP_ID", "?")

    if not _apps_json:
        await update.message.reply_text(
            f"Single-app mode.\n"
            f"  INSTAGRAM_APP_ID: {_default_id}\n"
            f"\nTo enable multi-app, set INSTAGRAM_APPS env var:"
            f"\n  INSTAGRAM_APPS=[{{\"id\":\"APP_ID_1\",\"secret\":\"SECRET_1\"}},{{\"id\":\"APP_ID_2\",\"secret\":\"SECRET_2\"}}]"
        )
        return
    try:
        _apps = json.loads(_apps_json)
    except Exception as e:
        await update.message.reply_text(f"INSTAGRAM_APPS parse error: {e}")
        return

    lines = [f"📱 Multi-app mode — {len(_apps)} apps configured", ""]
    for i, app in enumerate(_apps):
        _id = str(app.get("id", "?"))
        marker = " ← ACTIVE" if i == _cur_idx else ""
        lines.append(f"  #{i}: app_id={_id}{marker}")
    lines.append("")
    lines.append(f"Default (INSTAGRAM_APP_ID in .env): {_default_id}")
    lines.append(f"Active index: {_cur_idx}")
    lines.append("")
    lines.append("Use /igswitchapp to rotate to next app.")
    await update.message.reply_text("\n".join(lines))


def _extra_deployments():
    """Return list of (label, path) for all deployments this dashboard aggregates.
    First entry is local (label from DEPLOYMENT_LABEL or dir basename).
    EXTRA_DEPLOYMENTS accepts either 'path' or 'label:path' entries, comma-separated."""
    local_path = os.environ.get("REELSHIFT_DATA_DIR", "/data")
    local_label = os.environ.get("DEPLOYMENT_LABEL", "").strip() or (os.path.basename(local_path.rstrip("/")) or "local")
    out = [(local_label, local_path)]
    for entry in (os.environ.get("EXTRA_DEPLOYMENTS", "") or "").split(","):
        entry = entry.strip()
        if not entry:
            continue
        # Support "label:path" or bare "path"
        if ":" in entry and not entry.startswith("/"):
            label, _, p = entry.partition(":")
            label = label.strip()
            p = p.strip()
        else:
            p = entry
            label = os.path.basename(p.rstrip("/"))
        if p and os.path.isdir(p):
            out.append((label, p))
    return out


async def cmd_dashboard_followers(update, context):
    """Show all accounts sorted by followers (highest first). Reads from cache (instant)."""
    import insights as _insights_mod
    lines = ["📊 <b>Accounts by Followers</b>", ""]
    total_followers = 0
    total_accounts = 0
    all_results = []
    _last_updated = "?"
    for label, path in _extra_deployments():
        # Read from cached account_stats table (instant — no API calls)
        _old_data_dir = _insights_mod.DATA_DIR
        _insights_mod.DATA_DIR = path
        cached = _insights_mod.get_cached_followers()
        _insights_mod.DATA_DIR = _old_data_dir
        if not cached:
            all_results.append((label, "(cache empty)", -1))
            continue
        for name, count, ig_id, updated_at in cached:
            all_results.append((label, name, count))
            if count > 0:
                total_followers += count
            total_accounts += 1
            if updated_at and updated_at != "?":
                _last_updated = updated_at[:19]
    # Sort all by followers (highest first)
    all_results.sort(key=lambda x: x[2] if x[2] > 0 else -1, reverse=True)
    # Format output — flat list, @ prefix, no per-bot grouping
    for label, name, count in all_results:
        if name == "(cache empty)":
            continue
        if count >= 0:
            lines.append(f"@{name}: {count:,} followers")
        else:
            lines.append(f"@{name}: (error)")
    lines.append("")
    lines.append(f"<b>Total: {total_followers:,} followers across {total_accounts} accounts</b>")
    lines.append(f"<i>Cache last refreshed: {_last_updated} (every 6h)</i>")
    # Split into chunks of ~3500 chars to stay under Telegram's 4096 limit
    full_text = "\n".join(lines)
    if len(full_text) <= 4000:
        await update.message.reply_text(full_text, parse_mode="HTML")
    else:
        # Send in chunks
        chunk_lines = []
        chunk_len = 0
        part = 1
        for line in lines:
            if chunk_len + len(line) + 1 > 3500 and chunk_lines:
                await update.message.reply_text("\n".join(chunk_lines), parse_mode="HTML")
                chunk_lines = []
                chunk_len = 0
                part += 1
            chunk_lines.append(line)
            chunk_len += len(line) + 1
        if chunk_lines:
            await update.message.reply_text("\n".join(chunk_lines), parse_mode="HTML")


@admin_only
async def handle_captions_file(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Bulk import captions from a .txt file upload. One caption per line."""
    doc = update.message.document
    if not doc:
        return
    # Only handle .txt files
    if not (doc.file_name and doc.file_name.lower().endswith(".txt")):
        return
    try:
        # Download the file via the Telegram Bot API
        tg_file = await context.bot.get_file(doc.file_id)
        import tempfile as _tf
        tmp_path = _tf.NamedTemporaryFile(mode="wb", suffix=".txt", delete=False).name
        await tg_file.download_to_drive(tmp_path)
        # Read contents
        with open(tmp_path, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        os.unlink(tmp_path)
        # Split by lines, filter empty
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        if not lines:
            await update.message.reply_text("File is empty or has no valid caption lines.")
            return
        # Append all to captions.txt
        captions_path = os.path.join(
            os.environ.get("REELSHIFT_DATA_DIR", "/data"),
            "configs", "captions.txt"
        )
        os.makedirs(os.path.dirname(captions_path), exist_ok=True)
        needs_newline = False
        if os.path.exists(captions_path) and os.path.getsize(captions_path) > 0:
            with open(captions_path, "rb") as f:
                f.seek(-1, 2)
                needs_newline = f.read(1) != b"\n"
        with open(captions_path, "a", encoding="utf-8") as f:
            if needs_newline:
                f.write("\n")
            for line in lines:
                f.write(line + "\n")
        # Report
        import captions as _cap_mod
        status = _cap_mod.pool_status()
        await update.message.reply_text(
            f"\u2705 Added {len(lines)} captions from file!\n"
            f"Total in pool: {status['total']}\n"
            f"Used: {status['used']}\n"
            f"Remaining: {status['remaining']}"
        )
    except Exception as e:
        await update.message.reply_text(f"\u274c Failed to import captions: {e}")


async def cmd_igsetppa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Set per-account PPA override. Usage: /igsetppa <account> <N>

    Sets per-account posts-per-day override (1..25). Account must already
    be added. Effective on next /igcampaign. Use 'default' or 0 to clear.
    """
    parts = (update.message.text or "").split()
    if len(parts) != 3:
        await update.message.reply_text(
            "Usage: /igsetppa <account> <N>\n\n"
            "Sets per-account posts-per-day override (1..25).\n"
            "Account must already be added via /igadd or /igconnect.\n"
            "Use N=0 or 'default' to clear the override (fall back to deployment N)."
        )
        return
    name, n_str = parts[1].strip(), parts[2].strip().lower()

    acc = accounts_mod.get_account(name)
    if not acc:
        await update.message.reply_text(f"❌ Account '{name}' not found. Use /iglist or /igaccounts to see accounts.")
        return

    if n_str in ("0", "default", "clear", "none", "off"):
        new_ppa = None
    else:
        try:
            new_ppa = int(n_str)
        except ValueError:
            await update.message.reply_text(f"❌ Bad N: {n_str!r}. Must be integer 1..25 or 'default'.")
            return
        if new_ppa < 1 or new_ppa > 25:
            await update.message.reply_text(f"❌ N must be 1..25, got {new_ppa}")
            return

    if new_ppa is None:
        acc.pop("ppa", None)
    else:
        acc["ppa"] = new_ppa

    try:
        accounts_mod.save_account(acc)
    except Exception as e:
        await update.message.reply_text(f"❌ Save failed: {e}")
        return

    msg_n = new_ppa if new_ppa else "default (deployment N)"
    await update.message.reply_text(
        f"✅ @{acc['model_name']} ppa override set to {msg_n}.\n"
        f"Effective on next /igcampaign."
    )


async def cmd_igshowppa(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show per-account PPA overrides + the deployment default."""
    accs = accounts_mod.list_accounts()
    loop_state = sched_mod.load_state() or {}
    default_n = loop_state.get("N", "?")

    lines = [f"Deployment default N: *{default_n}*", "", "Per-account overrides:"]
    any_override = False
    for acc in accs:
        name = acc["model_name"]
        ppa = acc.get("ppa")
        if ppa is not None:
            lines.append(f"  @{name}: *{ppa}*")
            any_override = True
    if not any_override:
        lines.append("  (none — all accounts use deployment default)")

    await update.message.reply_text("\n".join(lines), parse_mode="Markdown")


async def cmd_igsetproxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Set a proxy for a specific IG account. Usage: /igsetproxy <username> <proxy_url>"""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    args_str = update.message.text.partition(" ")[2].strip()
    parts = args_str.split(" ", 1)
    if len(parts) < 2:
        await update.message.reply_text(
            "Usage: /igsetproxy <username> <proxy_url>\n\n"
            "Format: http://user:pass@host:port\n"
            "Or: http://host:port (no auth)"
        )
        return
    username = parts[0].lstrip("@")
    proxy_url = parts[1].strip()
    # Locate account file
    accounts_dir = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "configs", "accounts")
    path = os.path.join(accounts_dir, f"{username}.json")
    if not os.path.exists(path):
        await update.message.reply_text(f"Account file not found: {username}.json")
        return
    try:
        with open(path) as f:
            cfg = json.load(f)
        cfg["proxy_url"] = proxy_url
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, path)
        # Redacted echo (hide user:pass)
        import re as _re
        redacted = _re.sub(r'://[^@]+@', '://***:***@', proxy_url)
        await update.message.reply_text(f"Proxy set for @{username}: {redacted}")
    except Exception as e:
        await update.message.reply_text(f"Failed to set proxy: {e}")


async def cmd_igclearproxy(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Clear proxy for an IG account. Usage: /igclearproxy <username>"""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    username = update.message.text.partition(" ")[2].strip().lstrip("@")
    if not username:
        await update.message.reply_text("Usage: /igclearproxy <username>")
        return
    accounts_dir = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "configs", "accounts")
    path = os.path.join(accounts_dir, f"{username}.json")
    if not os.path.exists(path):
        await update.message.reply_text(f"Account file not found: {username}.json")
        return
    try:
        with open(path) as f:
            cfg = json.load(f)
        had = "proxy_url" in cfg
        cfg.pop("proxy_url", None)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(cfg, f, indent=2)
        os.replace(tmp, path)
        await update.message.reply_text(f"Proxy {'cleared' if had else 'was not set'} for @{username}")
    except Exception as e:
        await update.message.reply_text(f"Failed to clear proxy: {e}")


async def cmd_igproxies(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """List all accounts with their proxy status."""
    allowed = context.application.bot_data.get("allowed_user_ids", [])
    if allowed and update.effective_user.id not in allowed:
        await update.message.reply_text("Not authorized.")
        return
    accs = accounts_mod.list_accounts()
    if not accs:
        await update.message.reply_text("No accounts registered.")
        return
    import re as _re
    lines = [f"Account proxies ({len(accs)} accounts):\n"]
    for a in accs:
        p = a.get("proxy_url")
        if p:
            redacted = _re.sub(r'://[^@]+@', '://***:***@', p)
            lines.append(f"  @{a['model_name']} -> {redacted}")
        else:
            lines.append(f"  @{a['model_name']} -> (none)")
    msg = "\n".join(lines)
    # Chunk if too long
    if len(msg) > 3800:
        chunks = [msg[i:i+3800] for i in range(0, len(msg), 3800)]
        for c in chunks:
            await update.message.reply_text(c)
    else:
        await update.message.reply_text(msg)


async def handle_schedule_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.user_data.get("awaiting_schedule"):
        return

    bot_cfg = context.application.bot_data.get("bot_config", {})
    default_tz = bot_cfg.get("timezone", "UTC")

    try:
        times, tz = sched_mod.parse_schedule_input(update.message.text, default_tz)
    except ValueError as e:
        await update.message.reply_text(f"❌ {e}")
        return

    state = sched_mod.load_state() or {}
    if not state.get("queue"):
        context.user_data.pop("awaiting_schedule", None)
        await update.message.reply_text("❌ Queue disappeared.")
        return

    ppa = state.get("ppa", len(bot_cfg.get("windows", [])))
    if len(times) != ppa:
        await update.message.reply_text(
            f"❌ Expected *{ppa}* time(s), got *{len(times)}*.",
            
        )
        return

    context.user_data.pop("awaiting_schedule", None)

    # Group queue items by post_num
    accs = accounts_mod.list_accounts()
    by_post_num = {}
    for i, item in enumerate(state["queue"]):
        if item["status"] not in ("variant_ready", "scheduled"):
            continue
        by_post_num.setdefault(item["post_num"], []).append(i)

    # Generate randomized times per post_num
    schedule_times = sched_mod.assign_post_times(
        max((len(v) for v in by_post_num.values()), default=0),
        times, tz, jitter_minutes=20,
    )

    scheduler: sched_mod.CampaignScheduler = context.application.bot_data["sched"]

    earliest = None
    latest = None

    for post_num, item_indices in by_post_num.items():
        for slot, queue_idx in enumerate(item_indices):
            run_at = schedule_times[post_num][slot]
            state["queue"][queue_idx]["scheduled_at"] = run_at.isoformat()
            state["queue"][queue_idx]["status"] = "scheduled"
            scheduler.schedule_item(queue_idx, run_at)
            if earliest is None or run_at < earliest:
                earliest = run_at
            if latest is None or run_at > latest:
                latest = run_at

    state["schedule_set"] = True
    sched_mod.save_state(state)

    msg = "✅ *Schedule set!*\n"
    if earliest and latest:
        msg += (
            f"\nFirst post: {earliest.strftime('%H:%M %Z')}"
            f"\nLast post: {latest.strftime('%H:%M %Z')}"
        )
    await update.message.reply_text(msg, )


# ---------------- queue / today commands ----------------

@admin_only
async def cmd_igqueuestatus(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = sched_mod.load_state() or {}
    s = sched_mod.queue_summary(state)
    if not s.get("total"):
        await update.message.reply_text("Queue empty.")
        return
    parts = [f"*Total:* {s['total']}"]
    for k in ("pending", "variant_ready", "scheduled", "posted", "failed"):
        if k in s:
            parts.append(f"*{k}:* {s[k]}")
    await update.message.reply_text("\n".join(parts), )


@admin_only
async def cmd_igqueueclear(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Wipe queue, delete variants from R2, clear sources."""
    state = sched_mod.load_state() or {}
    scheduler: sched_mod.CampaignScheduler = context.application.bot_data["sched"]

    # Cancel all jobs
    scheduler.clear_all_jobs()

    # Delete variants from R2
    deleted = 0
    for item in state.get("queue", []):
        key = item.get("variant_r2_key")
        if key:
            try:
                delete_file(key)
                deleted += 1
            except Exception:
                pass

    # Clear local sources
    videos_mod.clear_sources()

    # Clear state
    sched_mod.clear_state()

    context.application.bot_data["collecting"] = False
    await update.message.reply_text(
        f"🗑️ Queue cleared.\nVariants removed from R2: {deleted}"
    )


@admin_only
async def cmd_today(update: Update, context: ContextTypes.DEFAULT_TYPE):
    state = sched_mod.load_state() or {}
    s = sched_mod.queue_summary(state)
    verbose = bool(context.args) and context.args[0].lower() == "verbose"

    if not s.get("total"):
        await update.message.reply_text("Today's queue is empty.")
        return

    if not verbose:
        parts = [f"*Today:* {s['total']} items"]
        for k in ("posted", "scheduled", "variant_ready", "pending", "failed"):
            if k in s:
                parts.append(f"  • {k}: {s[k]}")
        await update.message.reply_text("\n".join(parts), )
        return

    # Verbose: list each item
    lines = []
    bot_cfg = context.application.bot_data.get("bot_config", {})
    tz = sched_mod.resolve_timezone(bot_cfg.get("timezone", "UTC"))
    for item in state["queue"]:
        time_str = ""
        if item.get("scheduled_at"):
            t = dt.datetime.fromisoformat(item["scheduled_at"])
            time_str = t.astimezone(tz).strftime("%H:%M")
        emoji = {
            "pending": "⏳", "variant_ready": "📦", "scheduled": "🕒",
            "posted": "✅", "failed": "❌",
        }.get(item["status"], "❓")
        lines.append(
            f"{emoji} `{time_str:>5}` p{item['post_num']} @{item['account']}"
        )
    await _send_chunked(update.message, lines)


# ---------------- post execution ----------------

async def post_queue_item(app, queue_idx):
    """Called by scheduler when an item's time arrives."""
    state = sched_mod.load_state() or {}
    if not state.get("queue") or queue_idx >= len(state["queue"]):
        return
    item = state["queue"][queue_idx]
    if item["status"] != "scheduled":
        return  # already posted, failed, or canceled

    log.info(f"Firing post for item {queue_idx}: @{item['account']} p{item['post_num']}")

    # Pick a caption
    try:
        cap = captions.pick_captions(1)[0]
    except ValueError:
        sched_mod.update_item(queue_idx, {"status": "failed", "error": "Empty caption pool"})
        return

    item["caption"] = cap
    sched_mod.update_item(queue_idx, {"caption": cap})

    # Post the Reel using the cached variant URL.
    # If this account has an IG Login token, route via graph.instagram.com + that token.
    # Otherwise use FB Login: graph.facebook.com + per-account or global token.
    _ig_login = app.bot_data.get("iglogin")
    _iglogin_rec = _ig_login.get_token(item["ig_user_id"]) if _ig_login else None
    # Look up per-account proxy from account config
    _proxy_url = None
    try:
        for _a in accounts_mod.list_accounts():
            if _a.get("model_name") == item.get("account"):
                _proxy_url = _a.get("proxy_url")
                break
    except Exception:
        pass
    if _iglogin_rec:
        _token = _iglogin_rec["access_token"]
        _ig_kind = _iglogin_rec.get("kind", "classic")
        log.info(f"post_queue_item[{queue_idx}]: routing via IG Login (@{_iglogin_rec.get('username','?')}, kind={_ig_kind})" + (f" [proxy set]" if _proxy_url else ""))
        try:
            if _ig_kind == "unified":
                # Unified Login: graph.facebook.com + resumable upload (file fetched
                # to disk by the bot, not the R2 URL handed to Meta).
                media_id = await asyncio.to_thread(
                    _ig_login.publish_reel_unified,
                    item["ig_user_id"], item["variant_url"], cap, True, 10, 60, _proxy_url,
                )
            else:
                media_id = await asyncio.to_thread(
                    _ig_login.publish_reel,
                    item["ig_user_id"], item["variant_url"], cap, True, 10, 60, _proxy_url,
                )
            _iglogin_used = True
        except Exception as e:
            log.exception(f"Post raised for item {queue_idx} (IG Login)")
            sched_mod.update_item(queue_idx, {"status": "failed", "error": f"Exception: {e}"})
            return
        # Skip the FB Login path below by exiting the try block via 'else'
    else:
        _token = item.get("ig_access_token")
        _base = None
        _iglogin_used = False
    if not _iglogin_used:
        try:
            media_id = await asyncio.to_thread(
                _post_reel_sync,
                item["ig_user_id"], item["variant_url"], cap, True,
                _token, _base, _proxy_url,
            )
        except Exception as e:
            log.exception(f"Post raised for item {queue_idx}")
            sched_mod.update_item(queue_idx, {"status": "failed", "error": f"Exception: {e}"})
            return

    if media_id:
        state = sched_mod.update_item(queue_idx, {"status": "posted", "media_id": media_id, "error": None})
        # Record in posted_videos for per-account dedup (persists across source rotations)
        try:
            _acc = item.get("account", "")
            _sources_list = state.get("sources", []) if state else []
            _vidx = item.get("video_idx", 0)
            _src_path = _sources_list[_vidx] if _vidx < len(_sources_list) else ""
            _rid = sources_mod.get_remote_id_for_local_path(_src_path) if _src_path else ""
            _rname = ""
            if _rid:
                import sqlite3 as _sq3_pv
                _pv_db = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "sources.db")
                _pv_conn = _sq3_pv.connect(_pv_db)
                _pv_row = _pv_conn.execute("SELECT remote_name FROM source_items WHERE remote_id = ?", (_rid,)).fetchone()
                _pv_conn.close()
                _rname = _pv_row[0] if _pv_row else ""
            _src_cfg = sources_mod.get_source_config() or {}
            _src_idx = _src_cfg.get("current_source_idx", 0)
            sources_mod.record_posted_video(_acc, _rid, _rname, _src_idx, media_id)
        except Exception:
            log.debug("posted_videos: record skipped (non-critical)")
        # --- TikTok mirror: post the SAME video to TikTok if a linked account exists.
        # Link is by username (item["account"] == tiktok token username). TikTok is
        # dormant (no client) on IG-only bots -> this block is skipped. A TT failure
        # does NOT fail the IG post (already posted); it is recorded on the item.
        _tt = app.bot_data.get("tiktok")
        if _tt is not None and media_id:
            _tt_rec = None
            try:
                for _t in _tt.list_tokens():
                    if _t.get("username") == item.get("account"):
                        _tt_rec = _t
                        break
            except Exception:
                pass
            if _tt_rec:
                _tt_oid = _tt_rec["open_id"]
                _tt_extra = os.environ.get("TIKTOK_HASHTAGS", "").strip()
                _tt_cap = cap + ((" " + _tt_extra) if _tt_extra else "")
                log.info("post_queue_item[%s]: mirroring to TikTok @%s (open_id %s)",
                         queue_idx, item.get("account"), _tt_oid)
                try:
                    _tt_pid = await asyncio.to_thread(
                        _tt.publish_video, _tt_oid, item["variant_url"], _tt_cap)
                    sched_mod.update_item(queue_idx, {"tiktok_media_id": _tt_pid, "tiktok_error": None})
                except Exception as _tte:
                    log.warning("tiktok post failed for item %s: %s", queue_idx, _tte)
                    sched_mod.update_item(queue_idx, {"tiktok_error": str(_tte)[:300]})
    else:
        state = sched_mod.update_item(queue_idx, {"status": "failed", "error": "Posting failed"})

    # Cleanup variant from R2
    if item.get("variant_r2_key"):
        try:
            await asyncio.to_thread(delete_file, item["variant_r2_key"])
        except Exception:
            pass

    # Notify admin if all items done
    summary = sched_mod.queue_summary(state)
    pending_left = sum(summary.get(k, 0) for k in ("pending", "variant_ready", "scheduled"))
    if pending_left == 0:
        admin_id = app.bot_data.get("allowed_user_ids", [None])[0]
        if admin_id:
            try:
                # Build detailed failed-posts report for the Day complete message.
                # Lists ALL failed posts (not just first per account), grouped by account,
                # with post number, scheduled time, and full error message (truncated).
                _failed_items = [it for it in state.get("queue", []) if it.get("status") == "failed"]
                _failed_by_acc = {}
                for _it in _failed_items:
                    _acc = _it.get("account", "?")
                    _failed_by_acc.setdefault(_acc, []).append(_it)
                _failed_lines = ""
                if _failed_by_acc:
                    _failed_lines = (
                        f"\n\n❌ Failed posts ({len(_failed_items)} across "
                        f"{len(_failed_by_acc)} accounts):\n"
                    )
                    for _acc in sorted(_failed_by_acc.keys()):
                        _posts = _failed_by_acc[_acc]
                        _failed_lines += f"\n@{_acc} ({len(_posts)}):\n"
                        for _p in _posts:
                            _time_str = ""
                            try:
                                _sa = _p.get("scheduled_at", "")
                                if _sa:
                                    from datetime import datetime as _dt_mod
                                    _parsed = _dt_mod.fromisoformat(_sa)
                                    _time_str = _parsed.strftime("%H:%M")
                            except Exception:
                                _time_str = "?"
                            _err = (_p.get("error") or "unknown")[:200]
                            _failed_lines += f"  p{_p.get('post_num','?')} @ {_time_str} — {_err}\n"
                    if len(_failed_lines) > 3500:
                        _failed_lines = _failed_lines[:3500] + "\n... (truncated)"
                _total = summary.get('posted', 0) + summary.get('failed', 0)
                _success_pct = int((summary.get('posted', 0) / _total) * 100) if _total > 0 else 0
                await app.bot.send_message(
                    admin_id,
                    f"🏁 Day complete!\n"
                    f"Posted: {summary.get('posted', 0)} / Failed: {summary.get('failed', 0)} "
                    f"({_success_pct}% success)"
                    f"{_failed_lines}"
                )
            except Exception:
                pass


def _post_reel_sync(ig_id, video_url, caption, share_to_feed, access_token=None, base_url=None, proxy_url=None):
    token = access_token or TOKEN
    _base = base_url or BASE_URL
    _proxies_ps = {"http": proxy_url, "https": proxy_url} if proxy_url else None
    """Synchronous Reel posting with retry on transient Meta errors."""
    MAX_ATTEMPTS = 3
    RETRY_DELAY = 60
    RETRIABLE_ERRORS = ("2207076", "2207082", "2207020", "1363045", "2207085", "2207077")

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            create = requests.post(
                f"{_base}/{ig_id}/media",
                params={
                    "media_type": "REELS",
                    "video_url": video_url,
                    "caption": caption,
                    "share_to_feed": "true" if share_to_feed else "false",
                    "access_token": token,
                },
                timeout=30, proxies=_proxies_ps,
            ).json()
        except Exception as e:
            log.error(f"[{ig_id}] Container create exception (attempt {attempt}): {e}")
            if attempt < MAX_ATTEMPTS:
                time.sleep(RETRY_DELAY)
                continue
            return None

        if "id" not in create:
            log.error(f"[{ig_id}] Container creation failed (attempt {attempt}): {create}")
            return None

        container_id = create["id"]
        elapsed = 0
        final_status = None
        final_status_msg = ""
        while elapsed < 600:
            try:
                r = requests.get(
                    f"{_base}/{container_id}",
                    params={"fields": "status_code,status", "access_token": token},
                    timeout=30, proxies=_proxies_ps,
                ).json()
            except Exception as e:
                log.warning(f"[{ig_id}] Status check exception, retrying: {e}")
                time.sleep(5)
                elapsed += 5
                continue
            final_status = r.get("status_code")
            final_status_msg = r.get("status", "") or ""
            if final_status == "FINISHED":
                break
            if final_status in ("ERROR", "EXPIRED"):
                log.error(f"[{ig_id}] Container {final_status} (attempt {attempt}): {final_status_msg}")
                break
            time.sleep(5)
            elapsed += 5
        else:
            final_status = "TIMEOUT"
            log.error(f"[{ig_id}] Container timed out after {elapsed}s (attempt {attempt})")

        if final_status == "FINISHED":
            try:
                publish = requests.post(
                    f"{_base}/{ig_id}/media_publish",
                    params={"creation_id": container_id, "access_token": token},
                    timeout=30, proxies=_proxies_ps,
                ).json()
            except Exception as e:
                log.error(f"[{ig_id}] Publish exception: {e}")
                return None
            media_id = publish.get("id")
            if media_id:
                return media_id

            # Publish didn't return an id. Verify via GET - Meta sometimes processes
            # the post but returns a malformed publish response.
            log.error(f"[{ig_id}] Publish returned no id: {publish}")
            log.info(f"[{ig_id}] Verifying via GET /media...")
            try:
                time.sleep(5)
                verify = requests.get(
                    f"{_base}/{ig_id}/media",
                    params={"fields": "id,timestamp", "limit": 3, "access_token": token},
                    timeout=30, proxies=_proxies_ps,
                ).json()
                items = verify.get("data") or []
                if items:
                    recent_id = items[0].get("id")
                    ts_str = items[0].get("timestamp", "")
                    if ts_str:
                        from datetime import datetime, timezone, timedelta
                        post_time = datetime.fromisoformat(ts_str.replace("+0000", "+00:00"))
                        now = datetime.now(timezone.utc)
                        if (now - post_time) < timedelta(minutes=3):
                            log.info(f"[{ig_id}] Verified via GET, media_id={recent_id}")
                            return recent_id
                log.warning(f"[{ig_id}] No recent post matched on verify")
            except Exception as e:
                log.error(f"[{ig_id}] Verification check failed: {e}")
            return None

        # Failed - decide whether to retry
        is_retriable = (
            final_status in ("EXPIRED", "TIMEOUT")
            or any(code in final_status_msg for code in RETRIABLE_ERRORS)
        )
        if is_retriable and attempt < MAX_ATTEMPTS:
            log.info(f"[{ig_id}] Retriable failure, waiting {RETRY_DELAY}s before retry {attempt + 1}/{MAX_ATTEMPTS}")
            time.sleep(RETRY_DELAY)
            continue

        return None

    return None


# ---------------- video router ----------------

@admin_only
async def handle_video_message(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Routes incoming videos based on mode:
    - If collection mode active → add to source pool
    - If /postnow mode active → use manual single-post flow
    - Otherwise → tell VA to start a campaign first
    """
    msg = update.message
    media = msg.video or (
        msg.document if (msg.document and msg.document.mime_type
                         and msg.document.mime_type.startswith("video/")) else None
    )
    if not media:
        await msg.reply_text("Please send a video.")
        return

    if context.user_data.get("postnow_active"):
        await _handle_postnow_video(update, context, media)
        return

    if context.application.bot_data.get("collecting"):
        await handle_campaign_video(update, context, media)
        return

    await msg.reply_text(
        "ℹ️ Use /igcampaign to start a campaign, or /postnow for a one-off post."
    )


# ---------------- /postnow manual flow ----------------

@admin_only
async def cmd_postnow(update: Update, context: ContextTypes.DEFAULT_TYPE):
    accs = accounts_mod.list_accounts()
    if not accs:
        await update.message.reply_text("No accounts configured.")
        return
    if captions.pool_status()["total"] == 0:
        await update.message.reply_text("Caption pool empty. Add captions first.")
        return

    context.user_data["postnow_active"] = True
    await update.message.reply_text(
        "📤 Manual post mode. Send a video — you'll select target accounts."
    )


async def _handle_postnow_video(update, context, media):
    msg = update.message
    status = await msg.reply_text("📥 Downloading...")
    tmpdir = tempfile.mkdtemp(prefix="reelshift_postnow_")
    raw_path = os.path.join(tmpdir, "input.mp4")

    try:
        tg_file = await media.get_file()
        await tg_file.download_to_drive(raw_path)
    except Exception as e:
        await status.edit_text(f"❌ Download failed: {e}")
        return

    context.user_data["postnow_pending"] = {
        "raw_path": raw_path, "tmpdir": tmpdir, "selected": set(),
    }
    context.user_data.pop("postnow_active", None)

    size = os.path.getsize(raw_path)
    await status.edit_text(
        f"✅ Video ready ({size // 1024} KB).\nSelect account(s):",
        reply_markup=_postnow_keyboard(set()),
    )


def _postnow_keyboard(selected):
    accs = accounts_mod.list_accounts()
    rows = []
    for a in accs:
        mark = "✅" if a["model_name"] in selected else "⬜"
        rows.append([InlineKeyboardButton(
            f"{mark} @{a['model_name']}",
            callback_data=f"pn_toggle:{a['model_name']}"
        )])
    rows.append([
        InlineKeyboardButton("🌐 All", callback_data="pn_all"),
        InlineKeyboardButton("❌ Cancel", callback_data="pn_cancel"),
    ])
    rows.append([InlineKeyboardButton("🚀 Post", callback_data="pn_post")])
    return InlineKeyboardMarkup(rows)


@admin_only
async def handle_postnow_callback(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    data = query.data

    pending = context.user_data.get("postnow_pending")
    if not pending:
        await query.edit_message_text("⚠️ No pending video.")
        return

    if data == "pn_cancel":
        _cleanup_postnow(context)
        await query.edit_message_text("❌ Cancelled.")
        return

    if data == "pn_all":
        accs = accounts_mod.list_accounts()
        pending["selected"] = {a["model_name"] for a in accs}
        await query.edit_message_reply_markup(_postnow_keyboard(pending["selected"]))
        return

    if data.startswith("pn_toggle:"):
        name = data.split(":", 1)[1]
        if name in pending["selected"]:
            pending["selected"].discard(name)
        else:
            pending["selected"].add(name)
        await query.edit_message_reply_markup(_postnow_keyboard(pending["selected"]))
        return

    if data == "pn_post":
        if not pending["selected"]:
            await query.answer("Select at least one account", show_alert=True)
            return

        selected = sorted(pending["selected"])
        await query.edit_message_text(
            f"⚙️ Processing for {len(selected)} account(s)..."
        )
        result = await asyncio.to_thread(
            _postnow_process_and_post, pending["raw_path"], selected,
            context.application.bot_data.get("iglogin"),
        )
        lines = [f"✅ {result['ok_count']}/{len(selected)} posted:"]
        for r in result["results"]:
            if r["ok"]:
                lines.append(f"• @{r['name']} — “{r['caption']}”")
            else:
                lines.append(f"• @{r['name']} ❌ {r['error']}")
        await query.edit_message_text("\n".join(lines))
        _cleanup_postnow(context)


def _cleanup_postnow(context):
    pending = context.user_data.pop("postnow_pending", None)
    if pending:
        try:
            for f in os.listdir(pending["tmpdir"]):
                os.remove(os.path.join(pending["tmpdir"], f))
            os.rmdir(pending["tmpdir"])
        except Exception:
            pass


def _postnow_process_and_post(raw_path, selected_names, ig_client=None):
    """Same single-video flow as before, kept for emergency manual posting.
    Routes IG Login / Unified accounts through publish_reel[_unified]; falls back
    to FB Login (_post_reel_sync + ig_access_token) for legacy accounts."""
    results = []
    processed_path = None
    r2_key = None
    ok_count = 0

    try:
        processed_path = process_video(raw_path, output_dir=os.path.dirname(raw_path))
        url, r2_key = upload_file(processed_path, content_type="video/mp4")
        chosen = captions.pick_captions(len(selected_names))
        accs_by_name = {a["model_name"]: a for a in accounts_mod.list_accounts()}

        for name, cap in zip(selected_names, chosen):
            cfg = accs_by_name.get(name)
            if not cfg:
                results.append({"name": name, "ok": False, "error": "Not found"})
                continue
            _ig_rec = ig_client.get_token(cfg["ig_user_id"]) if ig_client else None
            if _ig_rec and _ig_rec.get("access_token"):
                if _ig_rec.get("kind") == "unified":
                    mid = ig_client.publish_reel_unified(cfg["ig_user_id"], url, cap)
                else:
                    mid = ig_client.publish_reel(cfg["ig_user_id"], url, cap)
            else:
                mid = _post_reel_sync(cfg["ig_user_id"], url, cap, True, cfg.get("ig_access_token"))
            if mid:
                results.append({"name": name, "ok": True, "caption": cap, "media_id": mid})
                ok_count += 1
            else:
                results.append({"name": name, "ok": False, "error": "Post failed", "caption": cap})

        time.sleep(15)
        delete_file(r2_key)
        r2_key = None
        return {"ok_count": ok_count, "results": results}
    except Exception as e:
        return {
            "ok_count": ok_count,
            "results": results + [
                {"name": n, "ok": False, "error": str(e)}
                for n in selected_names if not any(r["name"] == n for r in results)
            ],
        }
    finally:
        if processed_path and os.path.exists(processed_path):
            try: os.remove(processed_path)
            except: pass
        if r2_key:
            try: delete_file(r2_key)
            except: pass


# ---------------- bulk text router ----------------

@admin_only
async def handle_text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """
    Plain-text messages (no command) route to:
    - schedule input handler if awaiting_schedule
    - bulk caption handler if awaiting_captions
    """
    if context.user_data.get("awaiting_schedule"):
        await handle_schedule_input(update, context)
        return
    if context.user_data.get("awaiting_captions"):
        await handle_bulk_captions(update, context)
        return


async def handle_bulk_captions(update: Update, context: ContextTypes.DEFAULT_TYPE):
    context.user_data.pop("awaiting_captions", None)
    added, failed = [], []
    for line in update.message.text.split("\n"):
        cleaned = _strip_numbering(line)
        if not cleaned:
            continue
        try:
            idx = captions.add_caption(cleaned)
            added.append((idx, cleaned))
        except Exception as e:
            failed.append((cleaned, str(e)))

    if not added and not failed:
        await update.message.reply_text("⚠️ No captions found.")
        return
    msg = f"✅ Added {len(added)} caption(s)"
    if failed:
        msg += f"\n❌ {len(failed)} failed"
    await update.message.reply_text(msg)


# ---------------- application builder ----------------


@admin_only
async def cmd_igtoken(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Set or clear the session active token used for subsequent /igadd commands."""
    args = update.message.text.partition(" ")[2].strip()
    if not args:
        active = context.application.bot_data.get("active_token")
        if active:
            await update.message.reply_text(
                f"Active token: {active[:15]}...{active[-5:]}\n"
                f"Subsequent /igadd without inline ig_access_token will use this."
            )
        else:
            await update.message.reply_text(
                "No active token set. /igadd will use the default token from .env."
            )
        return
    if args.lower() in ("clear", "reset", "default", "none"):
        context.application.bot_data.pop("active_token", None)
        await update.message.reply_text(
            "✅ Cleared active token. /igadd will use default token from .env."
        )
        return
    context.application.bot_data["active_token"] = args
    await update.message.reply_text(
        f"✅ Active token set: {args[:15]}...{args[-5:]}\n"
        f"All subsequent /igadd will use this token until changed (or /igtoken clear)."
    )



# ---------- INSIGHTS COMMANDS (read-only, additive) ----------

@admin_only
async def cmd_insightsrefresh(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Manually refresh the insights cache from Meta Graph API."""
    import asyncio
    await update.message.reply_text("\u26a1 Refreshing insights from Graph API...")
    try:
        accounts = accounts_mod.list_accounts()
    except Exception as e:
        await update.message.reply_text(f"\u274c Failed to list accounts: {e}")
        return

    def _do_refresh():
        return insights_mod.refresh_all(accounts, TOKEN)

    try:
        total = await asyncio.to_thread(_do_refresh)
        await update.message.reply_text(
            f"\u2705 Refresh complete. {total} posts upserted across {len(accounts)} accounts."
        )
    except Exception as e:
        log.exception("Insights refresh failed")
        await update.message.reply_text(f"\u274c Refresh failed: {e}")


def _fmt_post_line(p):
    from datetime import datetime
    ts = p.get("timestamp", "")
    try:
        dt = datetime.fromisoformat(ts.replace("+0000", "+00:00"))
        ts_str = dt.strftime("%m-%d %H:%M")
    except Exception:
        ts_str = ts[:16]
    likes = p.get("like_count") or 0
    comments = p.get("comments_count") or 0
    views = p.get("views")
    views_str = f" \U0001f440 {views}" if views else ""
    return f"  {ts_str} @{p['username']}{views_str} \u2764\ufe0f {likes} \U0001f4ac {comments}"


def _deployment_insights_summary(path, since_iso, today_iso):
    """Per-deployment insights summary from {path}/state/insights.db.
    since_iso/today_iso are precomputed UTC ISO cutoffs (caller picks days vs hours
    window). Returns posts_today, post_count (window), account_count, likes,
    comments, last_polled."""
    db = os.path.join(path, "state", "insights.db")
    if not os.path.exists(db):
        return None
    try:
        import sqlite3
        conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        row = conn.execute("""
            SELECT COUNT(*) AS post_count,
                   COUNT(DISTINCT ig_user_id) AS account_count,
                   COALESCE(SUM(like_count), 0) AS total_likes,
                   COALESCE(SUM(comments_count), 0) AS total_comments,
                   COALESCE(SUM(CASE WHEN timestamp >= ? THEN 1 ELSE 0 END), 0) AS posts_today
            FROM posts WHERE timestamp >= ?
        """, (today_iso, since_iso)).fetchone()
        lp = conn.execute("SELECT MAX(last_polled) AS last FROM posts").fetchone()
        conn.close()
        d = dict(row) if row else {}
        d["last_polled"] = lp["last"] if lp else None
        return d
    except Exception:
        return None


def _deployment_status(last_polled):
    """Status emoji from last_polled freshness: green <=6h, yellow <=24h, red otherwise."""
    from datetime import datetime, timezone
    if not last_polled:
        return "\U0001f534"
    try:
        lp = datetime.fromisoformat(last_polled)
        if lp.tzinfo is None:
            lp = lp.replace(tzinfo=timezone.utc)
        age_h = (datetime.now(timezone.utc) - lp).total_seconds() / 3600
    except Exception:
        return "\U0001f534"
    if age_h <= 6:
        return "\U0001f7e2"
    if age_h <= 24:
        return "\U0001f7e1"
    return "\U0001f534"


@admin_only
async def cmd_insights(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Summary across all accounts for last 7 days, OR per-account if @username given."""
    args = update.message.text.partition(" ")[2].strip().split()
    if args and args[0].startswith("@"):
        username = args[0][1:]
        limit = int(args[1]) if len(args) > 1 and args[1].isdigit() else 5
        posts = insights_mod.query_account(username, limit=limit)
        if not posts:
            await update.message.reply_text(f"No cached posts for @{username}. Try /insightsrefresh first.")
            return
        lines = [f"\U0001f4ca @{username} \u2014 last {len(posts)} posts"]
        for p in posts:
            lines.append(_fmt_post_line(p))
            if p.get("permalink"):
                lines.append(f"    {p['permalink']}")
        await update.message.reply_text("\n".join(lines))
        return

    # Window: "7"->7d (weekly), "1"->1d (daily), "30"->30d, "6h"->6h (hourly); default 7d
    import re as _re
    from datetime import datetime as _dt, timezone as _tz, timedelta as _td
    window_label = "7d"
    since = (_dt.now(_tz.utc) - _td(days=7)).isoformat()
    if args:
        m = _re.match(r"^(\d+)([dh])?$", args[0].lower())
        if m:
            n = int(m.group(1)); unit = m.group(2) or "d"
            if unit == "h":
                window_label = f"{n}h"
                since = (_dt.now(_tz.utc) - _td(hours=n)).isoformat()
            else:
                window_label = f"{n}d"
                since = (_dt.now(_tz.utc) - _td(days=n)).isoformat()
    today_iso = _dt.now(_tz.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
    # Per-deployment blocks + COMBINED line
    blocks = []
    c_today = c_likes = c_comments = 0
    last_all = None
    for label, dpath in _extra_deployments():
        ds = _deployment_insights_summary(dpath, since, today_iso)
        if ds is None:
            blocks.append(f"\U0001f534 {label}\n  \U0001f4ec (no insights DB)")
            continue
        st = _deployment_status(ds["last_polled"])
        blocks.append(
            f"{st} {label}\n"
            f"  \U0001f4ec {ds['posts_today']} today \u00b7 {ds['post_count']} in {window_label}\n"
            f"  \u2764\ufe0f {ds['total_likes']} likes \u00b7 \U0001f4ac {ds['total_comments']} comments"
        )
        c_today += ds["posts_today"]; c_likes += ds["total_likes"]; c_comments += ds["total_comments"]
        if ds["last_polled"] and (last_all is None or ds["last_polled"] > last_all):
            last_all = ds["last_polled"]
    sep = "\u2501" * 16
    msg = f"\U0001f4ca Insights (last {window_label})\n\n" + "\n\n".join(blocks)
    msg += f"\n\n{sep}\nCOMBINED: \U0001f4ec {c_today} today \u00b7 \u2764\ufe0f {c_likes} \u00b7 \U0001f4ac {c_comments}"
    if last_all:
        msg += f"\n\nCache last updated: {last_all[:16]}"
    else:
        msg += "\n\n\u26a0\ufe0f Cache empty \u2014 run /insightsrefresh"
    await update.message.reply_text(msg)


@admin_only
async def cmd_engagement(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Today's posts with engagement."""
    posts = insights_mod.query_today()
    if not posts:
        await update.message.reply_text("No cached posts today. Try /insightsrefresh.")
        return
    total_likes = sum((p.get("like_count") or 0) for p in posts)
    total_comments = sum((p.get("comments_count") or 0) for p in posts)
    total_views = sum((p.get("views") or 0) for p in posts)
    has_views = any(p.get("views") for p in posts)
    lines = [
        f"\U0001f4ca Today \u2014 {len(posts)} posts",
        f"\u2764\ufe0f {total_likes}  \U0001f4ac {total_comments}"
        + (f"  \U0001f440 {total_views}" if has_views else ""),
        "",
    ]
    for p in posts[:30]:
        lines.append(_fmt_post_line(p))
    await update.message.reply_text("\n".join(lines))


@admin_only
async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Top 5 posts by views (or likes) in last N days."""
    args = update.message.text.partition(" ")[2].strip().split()
    days = int(args[0]) if args and args[0].isdigit() else 7
    posts = insights_mod.query_top(days=days, limit=5)
    if not posts:
        await update.message.reply_text(f"No cached posts in last {days} days.")
        return
    lines = [f"\U0001f3c6 Top 5 \u2014 last {days} days"]
    medals = ["\U0001f947", "\U0001f948", "\U0001f949", "\u2b50", "\u2b50"]
    for i, p in enumerate(posts):
        lines.append(f"{medals[i]} {_fmt_post_line(p).strip()}")
        if p.get("permalink"):
            lines.append(f"    {p['permalink']}")
    await update.message.reply_text("\n".join(lines))


# ---------- END INSIGHTS COMMANDS ----------



# ---------- DASHBOARD BOT (read-only, password-auth) ----------

def _dashboard_auth_file():
    return os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "."), "state", "dashboard_authorized.json")


def load_dashboard_authorized():
    p = _dashboard_auth_file()
    if not os.path.exists(p):
        return set()
    try:
        with open(p) as f:
            return set(json.load(f).get("authorized_user_ids", []))
    except Exception as e:
        log.warning(f"Failed to load dashboard auth file: {e}")
        return set()


def save_dashboard_authorized(user_ids):
    p = _dashboard_auth_file()
    os.makedirs(os.path.dirname(p), exist_ok=True)
    try:
        with open(p, "w") as f:
            json.dump({"authorized_user_ids": sorted(list(user_ids))}, f, indent=2)
    except Exception as e:
        log.error(f"Failed to save dashboard auth file: {e}")


def dashboard_auth(func):
    """Auth check for dashboard bot. Silent ignore if user not authorized."""
    @wraps(func)
    async def wrapper(update, context):
        user_id = update.effective_user.id
        authorized = context.application.bot_data.get("dashboard_authorized_users", set())
        if user_id not in authorized:
            return
        return await func(update, context)
    return wrapper


async def cmd_resetfallback(update, context):
    if sources_mod.clear_fallback_notified():
        await update.message.reply_text(
            "✅ Fallback notice reset. It will pin again the next time "
            "the new-content pool is exhausted."
        )
    else:
        await update.message.reply_text(
            "ℹ️ Fallback notice was not set — nothing to reset."
        )


async def cmd_dashboard_start(update, context):
    user_id = update.effective_user.id
    authorized = context.application.bot_data.get("dashboard_authorized_users", set())
    if user_id in authorized:
        await update.message.reply_text(
            "\U0001f44b Welcome back!\n\nUse /help to see available commands."
        )
    else:
        await update.message.reply_text(
            "\U0001f44b Welcome to the agency dashboard.\n\n"
            "Please authenticate:\n/login <password>"
        )


async def cmd_dashboard_login(update, context):
    args = update.message.text.partition(" ")[2].strip()
    password = context.application.bot_data.get("dashboard_password", "")
    user_id = update.effective_user.id

    if not args:
        await update.message.reply_text("Usage: /login <password>")
        return

    if not password or args != password:
        await update.message.reply_text("\u274c Invalid password.")
        return

    authorized = context.application.bot_data.get("dashboard_authorized_users", set())
    authorized = set(authorized)
    authorized.add(user_id)
    context.application.bot_data["dashboard_authorized_users"] = authorized
    save_dashboard_authorized(authorized)

    try:
        await context.bot.delete_message(
            chat_id=update.effective_chat.id,
            message_id=update.message.message_id,
        )
    except Exception:
        pass

    await update.message.reply_text(
        "\u2705 Authenticated.\n\nUse /help to see available commands."
    )


@dashboard_auth
async def cmd_dashboard_logout(update, context):
    user_id = update.effective_user.id
    authorized = set(context.application.bot_data.get("dashboard_authorized_users", set()))
    authorized.discard(user_id)
    context.application.bot_data["dashboard_authorized_users"] = authorized
    save_dashboard_authorized(authorized)
    await update.message.reply_text("\U0001f44b Logged out.")


async def cmd_dashboard_help(update, context):
    user_id = update.effective_user.id
    authorized = context.application.bot_data.get("dashboard_authorized_users", set())
    if user_id not in authorized:
        await update.message.reply_text("Please /login <password> first.")
        return
    await update.message.reply_text(
        "\U0001f4ca Commands:\n\n"
        "/insights \u2014 7-day summary\n"
        "/insights @username [N] \u2014 per-account\n"
        "/today \u2014 campaign status (✅ posted / 🕒 scheduled)\n"
        "/engagement \u2014 last 24h posts with likes/comments\n"
        "/top [days] \u2014 top performers\n"
        "/accounts \u2014 list accounts\n"
        "/logout \u2014 sign out"
    )


def _read_accounts(path):
    """Return sorted list of account model_names from {path}/configs/accounts/*.json."""
    d = os.path.join(path, "configs", "accounts")
    if not os.path.isdir(d):
        return []
    return sorted(f[:-5] for f in os.listdir(d) if f.endswith(".json"))


@dashboard_auth
async def cmd_dashboard_accounts(update, context):
    """List all accounts across every aggregated deployment (local + EXTRA_DEPLOYMENTS)."""
    by_label = []  # [(label, [names])]
    total = 0
    for label, path in _extra_deployments():
        names = _read_accounts(path)
        by_label.append((label, names))
        total += len(names)
    lines = [f"\U0001f4cb {total} accounts across {len(by_label)} deployment(s):"]
    for label, names in by_label:
        lines.append("")
        lines.append(f"<b>{label}</b> ({len(names)}):")
        for name in names:
            lines.append(f"  @{name}")
    full_text = "\n".join(lines)
    if len(full_text) <= 4000:
        await update.message.reply_text(full_text, parse_mode="HTML")
    else:
        # Chunk to stay under Telegram's 4096-char limit. Lines are atomic
        # (no HTML tag spans lines), so splitting between lines is safe.
        chunks = []
        cur = []
        cur_len = 0
        for line in lines:
            add = len(line) + 1
            if cur and cur_len + add > 3900:
                chunks.append("\n".join(cur))
                cur = []
                cur_len = 0
            cur.append(line)
            cur_len += add
        if cur:
            chunks.append("\n".join(cur))
        total_parts = len(chunks)
        for i, ch in enumerate(chunks, 1):
            await update.message.reply_text(ch + f"\n\n({i}/{total_parts})", parse_mode="HTML")


def build_dashboard_application(token: str, password: str):
    """Build a separate read-only dashboard bot Application."""
    from telegram.ext import Application, CommandHandler

    builder = Application.builder().token(token)
    base_url = os.environ.get("TELEGRAM_API_BASE_URL")
    if base_url:
        builder = builder.base_url(f"{base_url}/bot")
        builder = builder.local_mode(True)

    app = builder.build()

    app.bot_data["dashboard_password"] = password
    app.bot_data["dashboard_authorized_users"] = load_dashboard_authorized()

    # Public commands
    app.add_handler(CommandHandler("start", cmd_dashboard_start))
    app.add_handler(CommandHandler("login", cmd_dashboard_login))
    app.add_handler(CommandHandler("help", cmd_dashboard_help))

    # Auth-required dashboard commands
    app.add_handler(CommandHandler("logout", cmd_dashboard_logout))
    app.add_handler(CommandHandler("accounts", cmd_dashboard_accounts))

    # Reuse existing read-only handlers, but rewrap with dashboard auth
    app.add_handler(CommandHandler("insights", dashboard_auth(cmd_insights.__wrapped__)))
    app.add_handler(CommandHandler("today",    dashboard_auth(cmd_today.__wrapped__)))
    app.add_handler(CommandHandler("engagement", dashboard_auth(cmd_engagement.__wrapped__)))
    app.add_handler(CommandHandler("top",      dashboard_auth(cmd_top.__wrapped__)))
    app.add_handler(CommandHandler("followers", cmd_dashboard_followers))

    return app


# ---------- END DASHBOARD BOT ----------

@admin_only
async def cmd_igremovebulk(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """/igremovebulk @user1 @user2 ... — remove multiple IG accounts at once."""
    if not context.args:
        await update.message.reply_text(
            "Usage: /igremovebulk @user1 @user2 @user3\n"
            "Removes multiple IG account configs from this bot."
        )
        return

    _accounts_dir = os.path.join(
        os.environ.get("REELSHIFT_DATA_DIR", "/data"),
        "configs", "accounts"
    )
    removed = []
    not_found = []
    for arg in context.args:
        username = arg.lstrip("@").strip()
        if not username:
            continue
        config_path = os.path.join(_accounts_dir, f"{username}.json")
        if os.path.exists(config_path):
            try:
                os.remove(config_path)
                removed.append(username)
            except Exception as e:
                await update.message.reply_text(f"⚠️ Error removing @{username}: {e}")
        else:
            not_found.append(username)

    msg = f"✅ Removed {len(removed)} account(s):\n"
    for u in removed:
        msg += f"  @{u}\n"
    if not_found:
        msg += f"\n⚠️ Not found ({len(not_found)}):\n"
        for u in not_found:
            msg += f"  @{u}\n"
    msg += f"\nTotal accounts remaining: {len([f for f in os.listdir(_accounts_dir) if f.endswith('.json')])}"
    await update.message.reply_text(msg)


def build_application(bot_config):
    builder = (
        Application.builder()
        .token(bot_config["telegram_bot_token"])
        .connect_timeout(30).read_timeout(30).write_timeout(30).pool_timeout(10)
        .get_updates_connect_timeout(30).get_updates_read_timeout(30)
    )
    api_base = os.environ.get("TELEGRAM_API_BASE_URL")
    if api_base:
        builder = builder.base_url(f"{api_base}/bot").base_file_url(f"{api_base}/file/bot").local_mode(True)
        print(f"Using local Telegram Bot API: {api_base}")
    app = builder.build()
    app.bot_data["allowed_user_ids"] = bot_config.get("allowed_telegram_user_ids", [])
    app.bot_data["bot_config"] = bot_config
    app.bot_data["collecting"] = False

    # Link downloader for /addlink (Dropbox + Google Drive)
    _gkey = os.environ.get("GOOGLE_DRIVE_API_KEY", "").strip() or None
    _used_db = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "used_links.db")
    app.bot_data["link_downloader"] = link_dl_mod.LinkDownloader(google_api_key=_gkey, used_db_path=_used_db)

    # Instagram Login OAuth client (only initialized if env vars are set)
    _ig_app_id = os.environ.get("INSTAGRAM_APP_ID", "").strip()
    _ig_app_secret = os.environ.get("INSTAGRAM_APP_SECRET", "").strip()
    _ig_redirect_uri = os.environ.get("INSTAGRAM_REDIRECT_URI", "").strip()
    if _ig_app_id and _ig_app_secret and _ig_redirect_uri:
        _iglogin_path = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json")
        app.bot_data["iglogin"] = iglogin_mod.IGLoginClient(
            app_id=_ig_app_id,
            app_secret=_ig_app_secret,
            redirect_uri=_ig_redirect_uri,
            tokens_path=_iglogin_path,
        )
        print(f"IGLogin OAuth enabled: app_id={_ig_app_id}, redirect_uri={_ig_redirect_uri}")

        # --- TikTok Content Posting API client (optional; dormant unless
        # TIKTOK_CLIENT_KEY/SECRET/REDIRECT_URI are set). Mirrors the iglogin
        # init above. When absent, app.bot_data["tiktok"] stays None and every
        # TikTok call site is a no-op, so existing IG-only bots are unaffected.
        _tt_key = os.environ.get("TIKTOK_CLIENT_KEY", "").strip()
        _tt_secret = os.environ.get("TIKTOK_CLIENT_SECRET", "").strip()
        _tt_redirect = os.environ.get("TIKTOK_REDIRECT_URI", "").strip()
        if _tt_key and _tt_secret and _tt_redirect:
            _tt_tokens_path = os.path.join(
                os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "tiktok_tokens.json")
            app.bot_data["tiktok"] = tiktok_mod.TikTokClient(
                client_key=_tt_key, client_secret=_tt_secret,
                redirect_uri=_tt_redirect, tokens_path=_tt_tokens_path,
            )
            print(f"TikTok Content Posting API enabled: client_key={_tt_key}, redirect_uri={_tt_redirect}")
        else:
            app.bot_data["tiktok"] = None

        # Schedule daily background refresh of IG Login tokens
        async def _iglogin_refresh_task(context=None):
            _ig = app.bot_data.get("iglogin")
            if _ig is None:
                return
            try:
                # Build proxy map from account configs
                _proxy_map = {}
                try:
                    for _a in accounts_mod.list_accounts():
                        if _a.get("proxy_url"):
                            _proxy_map[_a["ig_user_id"]] = _a["proxy_url"]
                except Exception:
                    pass
                results = await asyncio.to_thread(_ig.refresh_all, 15, _proxy_map)
                if results:
                    ok = sum(1 for _r in results if _r.get("status") == "ok")
                    err = sum(1 for _r in results if _r.get("status") == "error")
                    print(f"IGLogin daily refresh: {ok} ok, {err} errors")
                if err > 0:
                    for _r in results:
                        if _r.get("status") == "error":
                            print(f"  REFRESH ERROR @{_r.get('username','?')}: {_r.get('error','?')}")
                # Unified token health: refresh_all skips unified tokens (no refresh
                # endpoint). Run a debug_token check using the UNIFIED app's id|secret,
                # and alert when a token is dead (client removed the app or moved the
                # account to another business portfolio).
                try:
                    _apps_list = json.loads(os.environ.get("INSTAGRAM_APPS", "[]") or "[]")
                    _apps_by_id = {str(_a.get("id", "")): _a.get("secret", "") for _a in _apps_list if _a.get("id")}
                    _unified_app = next((_a for _a in _apps_list if _a.get("config_id")), None)
                    if _unified_app and any(t.get("kind") == "unified" for t in _ig.list_tokens()):
                        _u_client = iglogin_mod.IGLoginClient(
                            app_id=str(_unified_app.get("id", "")),
                            app_secret=_unified_app.get("secret", ""),
                            redirect_uri=os.environ.get("INSTAGRAM_REDIRECT_URI", ""),
                            tokens_path=os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json"),
                            config_id=_unified_app.get("config_id", ""),
                        )
                        _uresults = await asyncio.to_thread(_u_client.debug_token_check, _proxy_map, _apps_by_id)
                        _invalid = [r for r in _uresults if r.get("status") in ("invalid", "error")]
                        if _uresults:
                            print(f"Unified debug_token: {len(_uresults)} checked, {len(_invalid)} invalid/error")
                        for _r in _invalid:
                            _umsg = (f"⚠️ Unified token needs reconnect: @{_r.get('username','?')} "
                                     f"({_r.get('status')}: {_r.get('error','?')}). "
                                     f"Ask the client to /igconnect again.")
                            print(_umsg)
                            for _aid in app.bot_data.get("allowed_user_ids", []):
                                try:
                                    await app.bot.send_message(_aid, _umsg)
                                except Exception:
                                    pass
                except Exception as _ue:
                    print(f"Unified debug_token check exception: {_ue}")
            except Exception as _e:
                import traceback; traceback.print_exc()
                print(f"IGLogin refresh task exception: {_e}")

        app.bot_data["_iglogin_refresh_task"] = _iglogin_refresh_task

        # If job_queue is available, schedule 24h repeating refresh
        if hasattr(app, "job_queue") and app.job_queue is not None:
            app.job_queue.run_repeating(
                _iglogin_refresh_task,
                interval=24 * 3600,  # daily
                first=3600,          # first run 1h after startup
                name="iglogin_refresh",
            )
            print("IGLogin refresh scheduled: every 24h via job_queue")
        else:
            print("IGLogin refresh: job_queue unavailable; use /igrefresh manually")

        # OAuth code poller - self-hosted relay (preferred) or legacy Cloudflare Worker.
        _relay_url = os.environ.get("OAUTH_RELAY_URL", "").strip().rstrip("/")
        _relay_bot = os.environ.get("OAUTH_BOT_ID", "").strip()
        _relay_secret = os.environ.get("OAUTH_POLL_SECRET", "").strip()
        _relay_legacy_cf = os.environ.get("OAUTH_RELAY_LEGACY_CF", "").strip().lower() in ("1", "true", "yes", "on")
        _cf_worker_url = os.environ.get("CF_OAUTH_WORKER_URL", "").strip().rstrip("/")
        _cf_poll_secret = os.environ.get("CF_OAUTH_POLL_SECRET", "").strip()
        if _relay_url and _relay_bot and _relay_secret and not _relay_legacy_cf:
            _poll_base = _relay_url
            _poll_auth = {"bot": _relay_bot, "secret": _relay_secret}
            _poll_mode = "relay"
        elif _cf_worker_url and _cf_poll_secret:
            _poll_base = _cf_worker_url
            _poll_auth = {"secret": _cf_poll_secret}
            _poll_mode = "cf"
        else:
            _poll_base = None
            _poll_auth = None
            _poll_mode = None
        if _poll_mode == "cf":
            async def _cf_oauth_poll_task(context=None):
                import requests as _req
                import json as _json
                import time as _time
                # Self-expiry check: if past stop_at, unschedule this job
                _stop_at = app.bot_data.get("cf_poller_stop_at", 0)
                if _stop_at > 0 and _time.time() >= _stop_at:
                    _job = app.bot_data.pop("cf_poller_job", None)
                    if _job:
                        try:
                            _job.schedule_removal()
                        except Exception:
                            pass
                    app.bot_data.pop("cf_poller_stop_at", None)
                    print("CF OAuth poller: auto-stopped (15 min timer expired)")
                    return
                _ig = app.bot_data.get("iglogin")
                if _ig is None:
                    return
                try:
                    _r = _req.get(f"{_cf_worker_url}/pending",
                                  params={"secret": _cf_poll_secret}, timeout=15)
                    if _r.status_code != 200:
                        return
                    pending = _r.json()
                except Exception as _e:
                    print(f"CF poller fetch error: {_e}")
                    return
                if not pending:
                    return
                for entry in pending:
                    _id = entry.get("id")
                    _payload = entry.get("code", "")
                    if "::" in _payload:
                        _code, _state = _payload.split("::", 1)
                    else:
                        _code, _state = _payload, ""
                    _consume = True
                    _notify = True
                    _msg_lines = []
                    try:
                        if _state.startswith("u."):
                            # Unified Login flow: route to the unified exchange.
                            # Resolve which app generated this state via pending_oauth.
                            # NOTE: pending_oauth is in-memory and is wiped on container
                            # restart. If the state is missing there (restart happened
                            # between /igconnect and the OAuth redirect), fall back to
                            # the unified app (first INSTAGRAM_APPS entry with a
                            # config_id) and exchange directly — the same path /igauth
                            # uses. Without this fallback a post-restart redirect loops
                            # forever as a "rejected" state: CF keeps redelivering it,
                            # the poller keeps raising before consuming.
                            _pending = app.bot_data.get("pending_oauth", {})
                            _pinfo = _pending.get(_state)
                            _apps_list = json.loads(os.environ.get("INSTAGRAM_APPS", "[]") or "[]")
                            if _pinfo:
                                _ai = _pinfo.get("app_idx", 0)
                                if _ai < 0 or _ai >= len(_apps_list):
                                    _ai = 0
                                _a = _apps_list[_ai]
                            else:
                                # State not in pending_oauth (likely wiped by restart).
                                # Fall back to the unified app (first with config_id).
                                _a = next((_x for _x in _apps_list if _x.get("config_id")), None)
                                if not _a:
                                    raise RuntimeError(
                                        f"unified state {_state[:16]} not in pending_oauth "
                                        f"and no config_id app to fall back to"
                                    )
                                print(
                                    f"CF poller: state {_state[:16]} not in pending_oauth "
                                    f"(restart wipe?); falling back to unified app "
                                    f"{_a.get('id')} for direct exchange."
                                )
                            _u_client = iglogin_mod.IGLoginClient(
                                app_id=str(_a.get("id", "")),
                                app_secret=_a.get("secret", ""),
                                redirect_uri=os.environ.get("INSTAGRAM_REDIRECT_URI", ""),
                                tokens_path=os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json"),
                                config_id=_a.get("config_id", "") or os.environ.get("META_CONFIG_ID", ""),
                            )
                            _records = await asyncio.to_thread(_u_client.exchange_code_unified, _code)
                            _msg_lines.append(f"Unified Login auto-connected ({len(_records)} account(s)):")
                            for _r in _records:
                                _un = _r.get("username", "?")
                                _uid = _r.get("user_id", "?")
                                _msg_lines.append(f"- @{_un} (uid {_uid})")
                                try:
                                    _cfg = {"model_name": _un, "ig_user_id": _uid, "share_to_feed": True}
                                    accounts_mod.add_account(_json.dumps(_cfg))
                                except Exception as _e:
                                    _msg_lines.append(f"  (account add note: {_e})")
                                print(f"CF poller: unified connected @{_un} ({_uid})")
                            _pending.pop(_state, None)
                        else:
                            record = await asyncio.to_thread(_ig.exchange_code, _code)
                            username = record.get("username", "?")
                            user_id = record.get("user_id", "?")
                            expires = record.get("expires_at", "?")[:10]
                            _msg_lines.append(f"IG Login auto-connected: @{username}")
                            _msg_lines.append(f"User ID: {user_id}")
                            _msg_lines.append(f"Expires: {expires}")
                            try:
                                _cfg = {"model_name": username, "ig_user_id": user_id, "share_to_feed": True}
                                accounts_mod.add_account(_json.dumps(_cfg))
                                _msg_lines.append("Auto-added to bot accounts.")
                            except Exception as _e:
                                _msg_lines.append(f"Account add note: {_e}")
                            print(f"CF poller: connected @{username} ({user_id})")
                    except Exception as _e:
                        _err_str = str(_e)
                        _msg_lines.append(f"OAuth exchange failed: {_err_str}")
                        print(f"CF poller exchange failed for id={_id}: {_err_str}")
                        if "already been used" in _err_str.lower() or "authorization code has been used" in _err_str.lower():
                            _notify = False
                    if _notify:
                     for _aid in app.bot_data.get("allowed_user_ids", []):
                        try:
                            await app.bot.send_message(_aid, "\n".join(_msg_lines))
                        except Exception:
                            pass
                    if _consume:
                        try:
                            _req.get(f"{_cf_worker_url}/consume",
                                     params={"secret": _cf_poll_secret, "id": _id}, timeout=10)
                        except Exception as _ce:
                            # Log instead of swallowing: if /consume fails, CF keeps
                            # redelivering the same entry and the poller loops on it.
                            print(f"CF poller: /consume FAILED for id={_id}: {_ce}")

            app.bot_data["_cf_oauth_poll_task"] = _cf_oauth_poll_task
            # On-demand mode: poller starts only via /igconnect, auto-stops after 15 min
            print(f"OAuth poller: cf mode ({_cf_worker_url}/pending, triggered by /igconnect)")
        elif _poll_mode == "relay":
            _relay_internal = os.environ.get("OAUTH_RELAY_INTERNAL_URL", "http://oauth-relay:8080").strip().rstrip("/")
            try:
                _poll_interval = float(os.environ.get("OAUTH_POLL_INTERVAL", "5") or 5)
            except Exception:
                _poll_interval = 5.0
            _state_dir = os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state")
            _poller_state_path = os.path.join(_state_dir, "relay_poller.json")
            _mock_flag_path = os.path.join(_state_dir, "relay_mock_meta")

            def _load_poller_state():
                try:
                    with open(_poller_state_path) as _f:
                        return json.load(_f) or {}
                except Exception:
                    return {}

            _pst = _load_poller_state()
            app.bot_data["relay_poller_path"] = _poller_state_path
            app.bot_data["relay_poller_paused"] = bool(_pst.get("paused", False))
            app.bot_data.setdefault("relay_seen_ids", {})
            app.bot_data.setdefault("relay_status", {"last_poll": 0, "last_success": 0, "last_error": None, "pending": 0, "backoff": 0, "next_allowed": 0})

            async def _relay_notify(_text):
                for _aid in app.bot_data.get("allowed_user_ids", []):
                    try:
                        await app.bot.send_message(_aid, _text)
                    except Exception:
                        pass

            def _relay_flow(_state):
                _p = _state.split(".")
                if len(_p) == 4:
                    return _p[1]
                if _state.startswith("u."):
                    return "u"
                return "c"

            async def _relay_handle(_req, _entry):
                _id = _entry.get("id")
                _payload = _entry.get("code", "")
                if "::" in _payload:
                    _code, _state = _payload.split("::", 1)
                else:
                    _code, _state = _payload, ""
                _seen = app.bot_data["relay_seen_ids"]
                _info = _seen.setdefault(_id, {"attempts": 0, "done": False})
                if _info.get("done"):
                    return
                _flow = _relay_flow(_state)
                _mock = os.path.exists(_mock_flag_path)
                try:
                    if _flow == "u":
                        _pending = app.bot_data.get("pending_oauth", {})
                        _pinfo = _pending.get(_state)
                        _apps_list = json.loads(os.environ.get("INSTAGRAM_APPS", "[]") or "[]")
                        if _pinfo:
                            _ai = _pinfo.get("app_idx", 0)
                            if _ai < 0 or _ai >= len(_apps_list):
                                _ai = 0
                            _a = _apps_list[_ai]
                        else:
                            _a = next((_x for _x in _apps_list if _x.get("config_id")), None)
                            if not _a:
                                raise RuntimeError("unified state not in pending_oauth and no config_id app")
                        _u_client = iglogin_mod.IGLoginClient(
                            app_id=str(_a.get("id", "")),
                            app_secret=_a.get("secret", ""),
                            redirect_uri=os.environ.get("INSTAGRAM_REDIRECT_URI", ""),
                            tokens_path=os.path.join(os.environ.get("REELSHIFT_DATA_DIR", "/data"), "state", "iglogin_tokens.json"),
                            config_id=_a.get("config_id", "") or os.environ.get("META_CONFIG_ID", ""),
                        )
                        if _mock:
                            _records = [{"user_id": "999000001", "username": "zzmock_unified", "kind": "unified"}]
                        else:
                            _records = await asyncio.to_thread(_u_client.exchange_code_unified, _code)
                        _names = []
                        for _r in _records:
                            _un = _r.get("username", "?")
                            _uid = _r.get("user_id", "?")
                            _names.append("@" + str(_un) + " (" + str(_uid) + ")")
                            try:
                                accounts_mod.add_account(json.dumps({"model_name": _un, "ig_user_id": _uid, "share_to_feed": True}))
                            except Exception as _e:
                                log.warning("relay poller: add_account note: %s", _redact(_e))
                        _pending.pop(_state, None)
                        await _relay_notify("IG connected (unified): " + ", ".join(_names))
                        log.info("relay poller: unified connected %s", ", ".join(_names))
                    elif _flow == "t":
                        _tt = app.bot_data.get("tiktok")
                        if _tt is None:
                            raise RuntimeError("no tiktok client configured (TIKTOK_CLIENT_KEY/SECRET/REDIRECT_URI)")
                        if _mock:
                            _record = {"open_id": "999000003", "username": "zzmock_tiktok"}
                        else:
                            _record = await asyncio.to_thread(_tt.exchange_code, _code)
                        _oid = str(_record.get("open_id", "?"))
                        _un = _record.get("username", "?")
                        await _relay_notify(
                            f"TikTok connected: @{_un} (open_id {_oid}). "
                            f"Links to IG account @{_un} by username at post time."
                        )
                        log.info("relay poller: tiktok connected @%s (%s)", _un, _oid)
                    else:
                        _igc = app.bot_data.get("iglogin")

                        if _igc is None:
                            raise RuntimeError("no iglogin client")
                        if _mock:
                            _record = {"user_id": "999000002", "username": "zzmock_classic", "expires_at": "2027-01-01T00:00:00"}
                        else:
                            _record = await asyncio.to_thread(_igc.exchange_code, _code)
                        _un = _record.get("username", "?")
                        _uid = _record.get("user_id", "?")
                        try:
                            accounts_mod.add_account(json.dumps({"model_name": _un, "ig_user_id": _uid, "share_to_feed": True}))
                        except Exception as _e:
                            log.warning("relay poller: add_account note: %s", _redact(_e))
                        await _relay_notify("IG connected (classic): @" + str(_un) + " (" + str(_uid) + ")")
                        log.info("relay poller: classic connected @%s (%s)", _un, _uid)
                    _info["done"] = True
                    try:
                        _req.get(_relay_internal + "/consume", params=dict(_poll_auth, id=_id), timeout=10)
                    except Exception:
                        pass
                except Exception as _e:
                    _info["attempts"] += 1
                    _msg = "exchange failed: " + _redact(_e)
                    app.bot_data["relay_status"]["last_error"] = _msg
                    log.warning("relay poller: id=%s %s (attempt %d)", _id, _msg, _info["attempts"])
                    if _info["attempts"] >= 3:
                        _info["done"] = True
                        try:
                            _req.get(_relay_internal + "/consume", params=dict(_poll_auth, id=_id), timeout=10)
                        except Exception:
                            pass
                        await _relay_notify("OAuth failed (flow " + str(_flow) + "): " + _msg)

            async def _relay_poll_tick(context=None):
                if app.bot_data.get("relay_poller_paused"):
                    return
                import requests as _req
                import time as _time
                _st = app.bot_data["relay_status"]
                _now = _time.time()
                if _now < _st.get("next_allowed", 0):
                    return
                _st["last_poll"] = _now
                try:
                    _r = _req.get(_relay_internal + "/pending", params=dict(_poll_auth), timeout=10)
                    _r.raise_for_status()
                    _pend = _r.json()
                    if not isinstance(_pend, list):
                        raise ValueError("pending not a list")
                except Exception as _e:
                    _st["backoff"] = min(max(1, (_st.get("backoff") or 1) * 2), 60)
                    _st["next_allowed"] = _now + _st["backoff"]
                    _st["last_error"] = "relay fetch failed: " + _redact(_e)
                    log.warning("relay poller: fetch failed (backoff %ss): %s", _st["backoff"], _redact(_e))
                    return
                _st["backoff"] = 0
                _st["next_allowed"] = 0
                _st["last_success"] = _now
                _st["pending"] = len(_pend)
                for _entry in _pend:
                    if not isinstance(_entry, dict):
                        continue
                    try:
                        await _relay_handle(_req, _entry)
                    except Exception as _e:
                        log.warning("relay poller: handler error: %s", _redact(_e))

            async def _relay_supervisor(context=None):
                if app.bot_data.get("relay_poller_paused"):
                    return
                try:
                    _names = {_j.name for _j in app.job_queue.jobs()}
                except Exception:
                    _names = set()
                if "relay_poll" not in _names:
                    app.job_queue.run_repeating(_relay_poll_tick, interval=_poll_interval, first=2, name="relay_poll")
                    log.warning("relay poller: restarted by supervisor")

            app.bot_data["_relay_poll_tick"] = _relay_poll_tick
            if hasattr(app, "job_queue") and app.job_queue is not None:
                app.job_queue.run_repeating(_relay_poll_tick, interval=_poll_interval, first=2, name="relay_poll")
                app.job_queue.run_repeating(_relay_supervisor, interval=30, first=15, name="relay_supervisor")
                print("OAuth poller: relay ALWAYS-ON (%s/pending every %ss, paused=%s)" % (_relay_internal, _poll_interval, app.bot_data["relay_poller_paused"]))
            else:
                print("OAuth poller: relay mode but job_queue unavailable")
        else:
            print("OAuth poller: neither OAUTH_RELAY_URL nor CF_OAUTH_WORKER_URL configured, skipping")
    else:
        app.bot_data["iglogin"] = None
        app.bot_data["_iglogin_refresh_task"] = None

    # Set up scheduler with the post callback
    async def post_cb(queue_idx):
        await post_queue_item(app, queue_idx)

    # V3: wrap post_cb so we can detect "campaign done" and trigger loop
    async def _post_cb_v3(_qidx):
        try:
            await post_cb(_qidx)
        finally:
            try:
                _s = app.bot_data.get("sched")
                # Filter to count only post jobs (IDs start with "post_").
                # The insights_poller is an interval job and is always in the
                # scheduler — without this filter, the check `len(jobs) == 0`
                # would never be True and the post-completion trigger would
                # never fire. (Bug discovered 2026-09-20: agency_a finished
                # 540 posts but didn't trigger iter 3 because of this.)
                _post_jobs = [j for j in _s.scheduler.get_jobs()
                              if (j.id or "").startswith("post_")]
                if _s and len(_post_jobs) == 0 and loop_mod.is_active():
                    # V4.4: give the just-fired post's status write a moment to land, then re-check.
                    import asyncio as _aio
                    await _aio.sleep(2)
                    _st = sched_mod.load_state() or {}
                    _pending_left = sum(1 for it in _st.get("queue", []) if it.get("status") not in ("posted","failed","cleared"))
                    if _pending_left > 0:
                        pass
                    else:
                        await _trigger_loop_iteration(app)
            except Exception:
                log.exception("loop check after post failed")

    # Store for main.py to use on restart (resume variant generation)
    app.bot_data["_run_variant_generation"] = _run_variant_generation
    sched = sched_mod.CampaignScheduler(_post_cb_v3)
    app.bot_data["sched"] = sched

    # Initialize posted_videos dedup table (persists across source rotations)
    try:
        sources_mod.init_posted_videos_db()
        log.info("posted_videos dedup table initialized")
    except Exception as e:
        log.warning(f"posted_videos init failed (non-critical): {e}")

    # Commands
    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("help", cmd_help))
    app.add_handler(CommandHandler("myig", cmd_myig))
    app.add_handler(CommandHandler("igadd", cmd_igadd))
    app.add_handler(CommandHandler("igtoken", cmd_igtoken))
    app.add_handler(CommandHandler("insights", cmd_insights))
    app.add_handler(CommandHandler("today", cmd_today))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("insightsrefresh", cmd_insightsrefresh))
    app.add_handler(CommandHandler("igremove", cmd_igremove))
    app.add_handler(CommandHandler("igremovebulk", cmd_igremovebulk))
    app.add_handler(CommandHandler("igcaption", cmd_igcaption))
    app.add_handler(CommandHandler("captions", cmd_captions))
    app.add_handler(CommandHandler("removecaption", cmd_removecaption))
    app.add_handler(CommandHandler("poolstatus", cmd_poolstatus))
    app.add_handler(CommandHandler("resetpool", cmd_resetpool))
    app.add_handler(CommandHandler("cancel", cmd_cancel))
    app.add_handler(CommandHandler("igcampaign", cmd_igcampaign))
    app.add_handler(CommandHandler("setsource", cmd_setsource))
    app.add_handler(CommandHandler("showsource", cmd_showsource))
    app.add_handler(CommandHandler("clearsource", cmd_clearsource))
    app.add_handler(CommandHandler("stoploop", cmd_stoploop))
    app.add_handler(CommandHandler("setn", cmd_setn))
    app.add_handler(CommandHandler("loopstatus", cmd_loopstatus))
    app.add_handler(CommandHandler("looptrigger", cmd_looptrigger))
    app.add_handler(CommandHandler("addlink", cmd_addlink))
    app.add_handler(CommandHandler("igconnect", cmd_igconnect))
    app.add_handler(CommandHandler("igauth", cmd_igauth))
    app.add_handler(CommandHandler("tiktokconnect", cmd_tiktokconnect))
    app.add_handler(CommandHandler("tiktokstatus", cmd_tiktokstatus))
    app.add_handler(CommandHandler("postnowtiktok", cmd_postnowtiktok))
    app.add_handler(CommandHandler("iglogintokens", cmd_iglogintokens))
    app.add_handler(CommandHandler("igconnectstop", cmd_igconnectstop))
    app.add_handler(CommandHandler("igconnectstatus", cmd_igconnectstatus))
    app.add_handler(CommandHandler("igconnectstart", cmd_igconnectstart))
    app.add_handler(CommandHandler("igsetproxy", cmd_igsetproxy))
    app.add_handler(CommandHandler("igclearproxy", cmd_igclearproxy))
    app.add_handler(CommandHandler("igproxies", cmd_igproxies))
    app.add_handler(CommandHandler("igsetppa", cmd_igsetppa))
    app.add_handler(CommandHandler("igshowppa", cmd_igshowppa))
    app.add_handler(CommandHandler("igswitchapp", cmd_igswitchapp))
    app.add_handler(CommandHandler("igshowapp", cmd_igshowapp))

    # Bulk captions import — send a .txt file, bot imports all lines
    # Bulk captions import — send a .txt file, bot imports all lines
    app.add_handler(MessageHandler(
        filters.Document.FileExtension("txt"),
        handle_captions_file
    ))
    app.add_handler(CommandHandler("postnowigtest", cmd_postnowigtest))
    app.add_handler(CommandHandler("igrefresh", cmd_igrefresh))
    app.add_handler(CommandHandler("igcampaigngo", cmd_igcampaigngo))
    app.add_handler(CommandHandler("igschedule", cmd_igschedule))
    app.add_handler(CommandHandler("igforceschedule", cmd_igforceschedule))
    app.add_handler(CommandHandler("igqueuestatus", cmd_igqueuestatus))
    app.add_handler(CommandHandler("igqueueclear", cmd_igqueueclear))
    app.add_handler(CommandHandler("resetfallback", cmd_resetfallback))
    app.add_handler(CommandHandler("engagement", cmd_engagement))
    app.add_handler(CommandHandler("postnow", cmd_postnow))

    # Video router
    video_filter = filters.VIDEO | (
        filters.Document.MimeType("video/mp4") | filters.Document.MimeType("video/quicktime")
    )
    app.add_handler(MessageHandler(video_filter, handle_video_message))

    # Inline keyboard for /postnow
    app.add_handler(CallbackQueryHandler(handle_postnow_callback, pattern="^pn_"))

    # Plain text router (for awaiting_schedule, awaiting_captions)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_router))

    return app