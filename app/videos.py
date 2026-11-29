"""
videos.py - manages today's source videos and per-(account, post_num) variants.
"""

import os
import uuid
import random
import shutil
import subprocess
import logging

from r2 import upload_file

log = logging.getLogger("videos")

DATA_DIR = os.environ.get("REELSHIFT_DATA_DIR", ".")
SOURCES_DIR = os.path.join(DATA_DIR, "state", "sources")
os.makedirs(SOURCES_DIR, exist_ok=True)


def add_source_video(local_input_path):
    if not os.path.exists(local_input_path):
        raise FileNotFoundError(local_input_path)

    new_name = f"src_{uuid.uuid4().hex}.mp4"
    new_path = os.path.join(SOURCES_DIR, new_name)
    shutil.move(local_input_path, new_path)

    # Keep source_items.local_path in sync with the moved file so
    # get_remote_id_for_local_path() resolves the remote_id for the
    # processed source path. Without this, posted_videos.remote_id is
    # recorded empty and the per-account dedup (scheduler.build_queue +
    # bot_worker.record_posted_video) is silently disabled, allowing the
    # same source video to be re-posted to an account after a queue
    # rebuild / FRESH_CONTENT_RESET.
    try:
        import sqlite3 as _sq3_av
        _sdb = os.path.join(DATA_DIR, "state", "sources.db")
        if os.path.exists(_sdb):
            _c = _sq3_av.connect(_sdb)
            _c.execute(
                "UPDATE source_items SET local_path=? WHERE local_path=?",
                (new_path, local_input_path),
            )
            _c.commit()
            _c.close()
    except Exception:
        log.debug("add_source_video: source_items local_path sync skipped")

    return new_path


def list_sources():
    if not os.path.isdir(SOURCES_DIR):
        return []
    return [
        os.path.join(SOURCES_DIR, f)
        for f in sorted(os.listdir(SOURCES_DIR))
        if f.endswith(".mp4")
    ]


def clear_sources():
    if not os.path.isdir(SOURCES_DIR):
        return
    for f in os.listdir(SOURCES_DIR):
        try:
            os.remove(os.path.join(SOURCES_DIR, f))
        except Exception as e:
            log.warning(f"Could not remove source {f}: {e}")


def assign_videos(num_accounts, num_videos, ppa):
    """Assign source videos to (account, post_num) pairs.

    ppa can be:
      - int: uniform posts-per-account (legacy behavior)
      - list[int]: per-account ppa override (length must equal num_accounts)
    """
    if isinstance(ppa, int):
        ppa_list = [ppa] * num_accounts
    elif isinstance(ppa, list):
        if len(ppa) != num_accounts:
            raise ValueError(f"ppa list length {len(ppa)} != num_accounts {num_accounts}")
        ppa_list = ppa
    else:
        raise TypeError(f"ppa must be int or list, got {type(ppa).__name__}")

    assignments = []
    for account_idx in range(num_accounts):
        for post_num in range(1, ppa_list[account_idx] + 1):
            video_idx = (account_idx + post_num - 1) % num_videos
            assignments.append((account_idx, post_num, video_idx))
    return assignments


def make_variant(source_path, output_dir):
    output_filename = f"var_{uuid.uuid4().hex}.mp4"
    output_path = os.path.join(output_dir, output_filename)

    # Randomly pick a variant tier (1=lighter, 2=medium, 3=stronger).
    # Each tier uses different param ranges so variants have visual variety
    # and no account consistently gets the same intensity level.
    # All tiers produce SSIM < 0.80 (safe against IG duplicate detection).
    tier = random.randint(1, 3)

    if tier == 1:
        # Tier 1: lighter — smaller crop, less noise. Expected SSIM ~0.76
        crop_x = random.randint(8, 15)
        crop_y = random.randint(12, 20)
        crop_w = random.randint(15, 30)
        crop_h = random.randint(20, 40)
        speed = round(random.uniform(0.975, 1.025), 4)
        brightness = round(random.uniform(-0.04, 0.04), 4)
        saturation = round(random.uniform(0.92, 1.08), 4)
        hue_shift = round(random.uniform(-4, 4), 2)
        audio_pitch = round(random.uniform(0.992, 1.008), 4)
        noise_strength = 3
    elif tier == 2:
        # Tier 2: medium — middle range. Expected SSIM ~0.74
        crop_x = random.randint(10, 20)
        crop_y = random.randint(15, 25)
        crop_w = random.randint(20, 40)
        crop_h = random.randint(30, 50)
        speed = round(random.uniform(0.97, 1.03), 4)
        brightness = round(random.uniform(-0.05, 0.05), 4)
        saturation = round(random.uniform(0.90, 1.10), 4)
        hue_shift = round(random.uniform(-5, 5), 2)
        audio_pitch = round(random.uniform(0.99, 1.01), 4)
        noise_strength = 5
    else:
        # Tier 3: stronger — larger crop, more noise. Expected SSIM ~0.72
        crop_x = random.randint(15, 25)
        crop_y = random.randint(20, 30)
        crop_w = random.randint(30, 50)
        crop_h = random.randint(40, 65)
        speed = round(random.uniform(0.965, 1.035), 4)
        brightness = round(random.uniform(-0.06, 0.06), 4)
        saturation = round(random.uniform(0.88, 1.12), 4)
        hue_shift = round(random.uniform(-6, 6), 2)
        audio_pitch = round(random.uniform(0.988, 1.012), 4)
        noise_strength = 7

    vf = (
        f"format=yuv420p,"
        f"scale='if(gt(ih,1920),-2,iw)':'if(gt(ih,1920),1920,ih)',"
        f"crop=in_w-{crop_x + crop_w}:in_h-{crop_y + crop_h}:{crop_x}:{crop_y},"
        f"setpts={1/speed}*PTS,"
        f"eq=brightness={brightness}:saturation={saturation},"
        f"hue=h={hue_shift},"
        f"noise=alls={noise_strength}:allf=t"
    )
    af = f"atempo={speed},asetrate=44100*{audio_pitch},aresample=44100"

    cmd = [
        "ffmpeg", "-y",
        "-i", source_path,
        "-map", "0:v:0",
        "-map", "0:a:0?",
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-vf", vf,
        "-af", af,
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-movflags", "+faststart",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
        output_path,
    ]

    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"ffmpeg variant FAILED for {source_path}:\n{result.stderr[-2000:]}")
        if os.path.exists(output_path):
            os.remove(output_path)
        raise RuntimeError("Variant generation failed")

    return output_path


def make_variant_and_upload(source_path, output_dir):
    variant_path = make_variant(source_path, output_dir)
    try:
        url, key = upload_file(variant_path, content_type="video/mp4")
        return url, key
    finally:
        try:
            os.remove(variant_path)
        except Exception:
            pass
