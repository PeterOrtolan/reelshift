"""
videos.py - manages today's source videos and per-(account, post_num) variants.
"""

import json
import os
import uuid
import random
import shutil
import subprocess
import logging
import math
from datetime import datetime, timedelta, timezone

from r2 import upload_file

log = logging.getLogger("videos")

FPS_CHOICES = [23.976, 24.0, 25.0, 29.97, 30.0]
SAMPLE_RATE = 44100

# Target the same ~6-7 Mbps profile as a phone export instead of letting
# CRF-only output balloon to 15-20 Mbps on grainy 1080p.
SPOOF_MAXRATE = os.environ.get("SPOOF_MAXRATE", "6M")
SPOOF_BUFSIZE = os.environ.get("SPOOF_BUFSIZE", "12M")
SPOOF_CRF = os.environ.get("SPOOF_CRF", "22")
SPOOF_PRESET = os.environ.get("SPOOF_PRESET", "fast")
SPOOF_AUDIO_BITRATE = os.environ.get("SPOOF_AUDIO_BITRATE", "192k")
SPOOF_TARGET_TRIM_MIN = float(os.environ.get("SPOOF_TARGET_TRIM_MIN", "0.20"))
SPOOF_TARGET_TRIM_MAX = float(os.environ.get("SPOOF_TARGET_TRIM_MAX", "0.40"))

# Mirroring is disabled entirely (breaks text/logos); mono stays optional.
SPOOF_MIRROR_PROB = 0.0
SPOOF_MONO_PROB = float(os.environ.get("SPOOF_MONO_PROB", "0"))

# --- extended spoofer controls (all optional; defaults preserve behavior) ---
FFMPEG_BIN  = os.environ.get("FFMPEG_BIN", "ffmpeg")
FFPROBE_BIN = os.environ.get("FFPROBE_BIN", "ffprobe")

SPOOF_STRENGTH = os.environ.get("SPOOF_STRENGTH", "").strip().lower()
SPOOF_TRIM_MODE = os.environ.get("SPOOF_TRIM_MODE", "random").strip().lower()
SPOOF_HASH_CHECK = os.environ.get("SPOOF_HASH_CHECK", "0").strip() == "1"
SPOOF_HASH_MAX_DIST = int(os.environ.get("SPOOF_HASH_MAX_DIST", "6") or 6)
SPOOF_COPIES = max(1, int(os.environ.get("SPOOF_COPIES", "1") or 1))
SPOOF_JOBS = max(1, int(os.environ.get("SPOOF_JOBS", "1") or 1))


def _pct_prob(env_name, fallback):
    v = os.environ.get(env_name)
    if v is None or str(v).strip() == "":
        return fallback
    try:
        return max(0.0, min(1.0, float(v) / 100.0))
    except ValueError:
        return fallback


SPOOF_MONO_PROB = _pct_prob("SPOOF_BW_PCT", SPOOF_MONO_PROB)

# Named strength presets. "medium" reproduces the previous defaults.
_STRENGTHS = {
    "minimal": dict(zoom=(1.02, 1.05), rot=(0.0, 1.0), bright=0.03, sat=(0.95, 1.05),
                    hue=3.0, noise=(2, 4), speed=(0.99, 1.01), pitch=(0.99, 1.01),
                    tempo=(0.99, 1.01), eq_gain=2, eq_freq=(300, 700),
                    reverb_p=0.20, unsharp_p=0.20, trim=(0.10, 0.25), gop=(40, 70)),
    "medium": dict(zoom=(1.06, 1.11), rot=(0.0, 2.5), bright=0.06, sat=(0.86, 1.14),
                   hue=7.0, noise=(5, 9), speed=(0.97, 1.03), pitch=(0.97, 1.03),
                   tempo=(0.98, 1.02), eq_gain=3, eq_freq=(200, 800),
                   reverb_p=0.50, unsharp_p=0.50, trim=(0.20, 0.40), gop=(30, 60)),
    "hard": dict(zoom=(1.10, 1.18), rot=(0.0, 4.0), bright=0.09, sat=(0.80, 1.20),
                 hue=10.0, noise=(7, 13), speed=(0.95, 1.05), pitch=(0.95, 1.05),
                 tempo=(0.96, 1.04), eq_gain=4, eq_freq=(150, 1000),
                 reverb_p=0.70, unsharp_p=0.70, trim=(0.30, 0.60), gop=(20, 50)),
    "extreme": dict(zoom=(1.15, 1.25), rot=(0.0, 6.0), bright=0.12, sat=(0.72, 1.28),
                    hue=14.0, noise=(9, 18), speed=(0.93, 1.07), pitch=(0.93, 1.07),
                    tempo=(0.94, 1.06), eq_gain=6, eq_freq=(100, 1200),
                    reverb_p=0.85, unsharp_p=0.85, trim=(0.40, 0.80), gop=(15, 45)),
}


def _spec_for(strength):
    return _STRENGTHS.get((strength or SPOOF_STRENGTH or "medium").strip().lower(),
                          _STRENGTHS["medium"])


def _resolve_strength(rng, strength=None):
    """Explicit strength, or a weighted random pick per variant when unset/random."""
    s = (strength or SPOOF_STRENGTH or "").strip().lower()
    if s in ("", "random"):
        return rng.choices(["minimal", "medium", "hard", "extreme"],
                           weights=[2, 4, 3, 1], k=1)[0]
    return s if s in _STRENGTHS else "medium"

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
    """pp a is int (uniform) or list[int] (per-account override)."""
    if isinstance(ppa, int):
        ppa_list = [ppa] * num_accounts
    elif isinstance(ppa, (list, tuple)):
        if len(ppa) != num_accounts:
            raise ValueError(f"ppa list length {len(ppa)} != num_accounts {num_accounts}")
        ppa_list = list(ppa)
    else:
        raise TypeError(f"ppa must be int or list, got {type(ppa).__name__}")
    assignments = []
    for account_idx in range(num_accounts):
        for post_num in range(1, ppa_list[account_idx] + 1):
            video_idx = (account_idx + post_num - 1) % num_videos
            assignments.append((account_idx, post_num, video_idx))
    return assignments


def _probe(path):
    """Return even width/height, duration and audio presence via ffprobe."""
    cmd = [
        FFPROBE_BIN, "-v", "quiet", "-print_format", "json",
        "-show_format", "-show_streams", path,
    ]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    if r.returncode != 0:
        raise RuntimeError(f"ffprobe failed for {path}: {r.stderr.strip()[-500:]}")
    info = json.loads(r.stdout)
    v = next((s for s in info.get("streams", []) if s.get("codec_type") == "video"), None)
    if not v:
        raise RuntimeError(f"no video stream in {path}")
    w, h = int(v["width"]), int(v["height"])
    w -= w % 2
    h -= h % 2
    try:
        duration = float(info["format"]["duration"])
    except (KeyError, ValueError, TypeError):
        duration = 0.0
    has_audio = any(s.get("codec_type") == "audio" for s in info.get("streams", []))
    return {"width": w, "height": h, "duration": duration, "has_audio": has_audio}


def _spoof_creation_time(rng):
    dt = datetime.now(timezone.utc) - timedelta(
        days=rng.randint(1, 300), seconds=rng.randint(0, 86399))
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000000Z")


def _random_params(rng, strength=None):
    lvl = _resolve_strength(rng, strength)
    spec = _STRENGTHS[lvl]
    pitch = round(rng.uniform(*spec["pitch"]), 4)
    target_trim = round(rng.uniform(*spec["trim"]), 3)
    if SPOOF_TRIM_MODE == "off":
        target_trim = 0.0
    p = {
        "zoom": round(rng.uniform(*spec["zoom"]), 4),
        "rotate_deg": round(rng.uniform(*spec["rot"]), 2) * (1 if rng.random() < 0.5 else -1),
        "brightness": round(rng.uniform(-spec["bright"], spec["bright"]), 4),
        "saturation": round(rng.uniform(*spec["sat"]), 4),
        "hue_deg": round(rng.uniform(-spec["hue"], spec["hue"]), 2),
        "noise": rng.randint(*spec["noise"]),
        "noise_seed": rng.randint(0, 2 ** 31 - 1),
        "fps": rng.choice(FPS_CHOICES),
        "target_trim": target_trim,
        "trim_split": round(rng.uniform(0.35, 0.65), 3),
        "speed": round(rng.uniform(*spec["speed"]), 4),
        "dim_jitter_w": rng.choice([0, 2]),
        "dim_jitter_h": rng.choice([0, 2]),
        "mirror": False,
        "mono": rng.random() < SPOOF_MONO_PROB,
        "unsharp": rng.random() < spec["unsharp_p"],
        "creation_time": _spoof_creation_time(rng),
        "pitch": pitch,
        "tempo_comp": round(1.0 / pitch, 4),
        "tempo": round(rng.uniform(*spec["tempo"]), 4),
        "eq_freq": rng.randint(*spec["eq_freq"]),
        "eq_gain": rng.randint(-spec["eq_gain"], spec["eq_gain"]),
        "reverb": rng.random() < spec["reverb_p"],
        "gop": rng.randint(*spec["gop"]),
        "strength": lvl,
    }
    if p["mirror"] and p["mono"]:
        p["mono"] = False
    return p


def _build_filters(params, width, height, duration, has_audio):
    W, H = width, height
    z = params["zoom"]
    speed = params["speed"]

    out_w = W - params["dim_jitter_w"]
    out_h = H - params["dim_jitter_h"]
    out_w -= out_w % 2
    out_h -= out_h % 2
    params["out_w"] = max(2, out_w)
    params["out_h"] = max(2, out_h)
    out_w, out_h = params["out_w"], params["out_h"]

    fps = params["fps"]
    if abs(fps - 29.97) < 1e-6:
        fps_expr = "30000/1001"
    elif abs(fps - 23.976) < 1e-6:
        fps_expr = "24000/1001"
    else:
        fps_expr = "%g" % fps

    # Keep final duration in the target range even when speed != 1.0:
    # out_dur is the source span processed, so out_dur / speed = target_dur.
    target_trim = params.get("target_trim", 0.30)
    if duration and duration > 0:
        target_dur = max(1.0, duration - target_trim)
        out_dur = min(duration, target_dur * speed)
        actual_trim = max(0.0, duration - out_dur)
        trim_start = actual_trim * params.get("trim_split", 0.5)
        if params.get("scene_trim_start") is not None:
            trim_start = max(0.0, min(float(params["scene_trim_start"]), max(0.0, duration - 1.0)))
            out_dur = min(out_dur, duration - trim_start)
        trim_end = max(0.0, duration - out_dur - trim_start)
        expect_dur = out_dur / speed if speed else out_dur
    else:
        out_dur = 0.0
        trim_start = 0.0
        trim_end = 0.0
        expect_dur = 0.0
    params["trim_start"] = round(trim_start, 3)
    params["trim_end"] = round(trim_end, 3)

    # Rotate first, then a SINGLE centered zoom-crop. The zoom is padded just
    # enough that the centered WxH crop sits fully inside the rotated frame, so
    # no black corners appear. The old chain did a second crop with an
    # independent cx/cy offset and then upscaled it; on smaller sources (e.g.
    # 576px wide) that removed up to ~31% of the width from one side and
    # stretched it back, which looked like the video was cut/mangled.
    _theta = abs(params["rotate_deg"]) * math.pi / 180.0
    _need = math.cos(_theta) + (max(W / H, H / W)) * math.sin(_theta)
    z = max(z, _need * 1.01)
    params["zoom"] = round(z, 4)
    vf_parts = [
        f"rotate={params['rotate_deg']}*PI/180:fillcolor=black",
        f"scale=iw*{z}:ih*{z}",
        f"crop={W}:{H}",
        f"scale={out_w}:{out_h}",
    ]
    vf_parts += [
        f"eq=brightness={params['brightness']}:saturation={params['saturation']}",
        "hue=s=0" if params["mono"] else f"hue=h={params['hue_deg']}",
    ]
    if params["unsharp"]:
        vf_parts.append("unsharp=5:5:0.5:5:5:0.0")
    vf_parts += [
        f"noise=alls={params['noise']}:allf=t+u:all_seed={params['noise_seed']}",
        f"fps={fps_expr}",
    ]
    if out_dur > 0:
        vf_parts.append(f"trim=start=0:end={out_dur:.3f}")
    vf_parts.append(f"setpts=(PTS-STARTPTS)/{speed}")
    vf_parts.append("format=yuv420p")
    vf = ",".join(vf_parts)

    af = None
    if has_audio:
        af_parts = []
        if out_dur > 0:
            af_parts.append(f"atrim=0:{out_dur:.3f}")
        af_parts += [
            "asetpts=PTS-STARTPTS",
            f"asetrate={SAMPLE_RATE}*{params['pitch']}",
            f"aresample={SAMPLE_RATE}",
            f"atempo={params['tempo_comp']}",
            f"atempo={speed}",
            f"atempo={params['tempo']}",
            f"equalizer=f={params['eq_freq']}:width_type=h:width=200:g={params['eq_gain']}",
        ]
        if params["reverb"]:
            af_parts.append("aecho=0.8:0.9:1000|1800:0.3|0.2")
        af = ",".join(af_parts)
    return vf, af, trim_start, expect_dur


def _validate_output(path, src_duration, expect_dur):
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        raise RuntimeError(f"output missing or empty: {path}")
    info = _probe(path)
    if info["duration"] < 0.8:
        raise RuntimeError(f"output duration insane: {info['duration']}")
    if expect_dur > 0 and abs(info["duration"] - expect_dur) > 1.5:
        raise RuntimeError(
            f"output duration {info['duration']:.2f}s far from expected "
            f"{expect_dur:.2f}s (source {src_duration:.2f}s)")
    return info


def _scene_cuts(path, threshold=0.30):
    cmd = [FFMPEG_BIN, "-hide_banner", "-nostdin", "-i", path,
           "-vf", f"select='gt(scene,{threshold})',showinfo", "-an", "-f", "null", "-"]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    cuts = []
    for line in r.stderr.splitlines():
        if "pts_time:" in line:
            try:
                cuts.append(float(line.split("pts_time:")[1].split()[0]))
            except (IndexError, ValueError):
                pass
    return cuts


def _frame_hash(path, at=0.0):
    cmd = [FFMPEG_BIN, "-hide_banner", "-nostdin", "-loglevel", "error",
           "-ss", f"{max(0.0, at):.3f}", "-i", path, "-frames:v", "1",
           "-vf", "scale=9:8,format=gray", "-f", "rawvideo", "-"]
    r = subprocess.run(cmd, capture_output=True, timeout=30)
    buf = r.stdout
    if len(buf) < 72:
        raise RuntimeError("hash: short frame")
    bits = 0
    n = 0
    for row in range(8):
        for col in range(8):
            if buf[row * 9 + col] > buf[row * 9 + col + 1]:
                bits |= (1 << n)
            n += 1
    return bits


def _hash_distance(a, b):
    return bin(a ^ b).count("1")


def make_variant(source_path, output_dir):
    output_filename = f"var_{uuid.uuid4().hex}.mp4"
    output_path = os.path.join(output_dir, output_filename)

    src = _probe(source_path)
    if src["duration"] and src["duration"] < 1.5:
        raise RuntimeError(f"source too short ({src['duration']:.2f}s), need >= 1.5s")

    rng = random.Random()
    params = _random_params(rng)
    if SPOOF_TRIM_MODE == "scene":
        try:
            _cuts = _scene_cuts(source_path)
            if _cuts:
                _want = rng.random() * max(0.0, src["duration"] - 1.0)
                params["scene_trim_start"] = min(_cuts, key=lambda c: abs(c - _want))
                log.info("scene trim: %d cuts, picked %.2fs", len(_cuts), params["scene_trim_start"])
        except Exception as e:
            log.debug("scene trim skipped: %s", e)
    vf, af, trim_start, expect_dur = _build_filters(
        params, src["width"], src["height"], src["duration"], src["has_audio"])

    cmd = [
        FFMPEG_BIN, "-y", "-nostdin", "-loglevel", "error",
        "-ss", f"{trim_start:.3f}",
        "-i", source_path,
        "-map", "0:v:0",
        "-threads", "2",
    ]
    if src["has_audio"]:
        cmd += ["-map", "0:a:0?"]
    cmd += [
        "-map_metadata", "-1",
        "-map_chapters", "-1",
        "-metadata", f"creation_time={params['creation_time']}",
        "-metadata", "make=Apple",
        "-metadata", "model=iPhone 14 Pro",
        "-metadata", "com.apple.quicktime.software=17.5.1",
        "-metadata:s:v:0", "encoder=H.264",
        "-metadata:s:v:0", "handler_name=Core Media Video",
        "-metadata:s:v:0", "vendor_id=FFMP",
    ]
    if src["has_audio"]:
        cmd += ["-metadata:s:a:0", "handler_name=Core Media Audio"]
    cmd += [
        "-vf", vf,
        "-c:v", "libx264", "-preset", SPOOF_PRESET, "-crf", SPOOF_CRF,
        "-maxrate", SPOOF_MAXRATE, "-bufsize", SPOOF_BUFSIZE,
        "-pix_fmt", "yuv420p",
        "-g", str(params["gop"]),
        "-shortest",
        "-movflags", "+faststart+use_metadata_tags",
        "-fflags", "+bitexact",
        "-flags:v", "+bitexact",
        "-flags:a", "+bitexact",
    ]
    if src["has_audio"] and af:
        cmd += ["-af", af, "-c:a", "aac", "-b:a", SPOOF_AUDIO_BITRATE,
                "-ar", str(SAMPLE_RATE)]
    else:
        cmd += ["-an"]
    cmd += ["-f", "mov"]
    cmd.append(output_path)

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    if result.returncode != 0:
        log.error(f"ffmpeg variant FAILED for {source_path}:\n{result.stderr[-2000:]}")
        if os.path.exists(output_path):
            os.remove(output_path)
        raise RuntimeError("Variant generation failed")

    _validate_output(output_path, src["duration"], expect_dur)
    if SPOOF_HASH_CHECK:
        try:
            dist = _hash_distance(_frame_hash(source_path, trim_start), _frame_hash(output_path, 0.0))
            log.info("perceptual hash distance: %d (min %d)", dist, SPOOF_HASH_MAX_DIST)
            if dist < SPOOF_HASH_MAX_DIST:
                log.warning("hash distance %d < %d: variant may be too similar", dist, SPOOF_HASH_MAX_DIST)
        except Exception as e:
            log.debug("hash check skipped: %s", e)
    log.info("variant params: %s", json.dumps(params, sort_keys=True))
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


def make_variants(source_path, output_dir, copies=None, jobs=None):
    copies = max(1, int(copies or SPOOF_COPIES))
    jobs = max(1, int(jobs or SPOOF_JOBS))
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        return list(ex.map(lambda _: make_variant(source_path, output_dir), range(copies)))


def _cli():
    import argparse
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    ap = argparse.ArgumentParser(description="Generate N spoofed variants per input with named strength.")
    ap.add_argument("inputs", nargs="+")
    ap.add_argument("-o", "--out", default=".")
    ap.add_argument("-c", "--copies", type=int, default=None)
    ap.add_argument("-j", "--jobs", type=int, default=None)
    ap.add_argument("-s", "--strength", choices=sorted(_STRENGTHS), default=None)
    ap.add_argument("--trim-mode", choices=["random", "scene", "off"], default=None)
    ap.add_argument("--no-trim", action="store_true")
    ap.add_argument("--bw-pct", type=float, default=None)
    ap.add_argument("--hash-check", action="store_true")
    args = ap.parse_args()
    g = globals()
    if args.strength:
        g["SPOOF_STRENGTH"] = args.strength
    if args.trim_mode:
        g["SPOOF_TRIM_MODE"] = args.trim_mode
    if args.no_trim:
        g["SPOOF_TRIM_MODE"] = "off"
    if args.bw_pct is not None:
        g["SPOOF_MONO_PROB"] = max(0.0, min(1.0, args.bw_pct / 100.0))
    if args.hash_check:
        g["SPOOF_HASH_CHECK"] = True
    os.makedirs(args.out, exist_ok=True)
    copies = max(1, args.copies or SPOOF_COPIES)
    jobs = max(1, args.jobs or SPOOF_JOBS)
    tasks = [src for src in args.inputs for _ in range(copies)]
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=jobs) as ex:
        for p in ex.map(lambda src: make_variant(src, args.out), tasks):
            print(p)
    print("done: %d variants -> %s" % (len(tasks), args.out))


if __name__ == "__main__":
    _cli()

def upload_original_only(source_path, output_dir=None):
    """
    Elvie fork: skip ffmpeg, upload original file directly to R2.
    Signature matches make_variant_and_upload so bot_worker can swap them.
    """
    if not os.path.exists(source_path):
        raise FileNotFoundError(source_path)
    url, key = upload_file(source_path, content_type="video/mp4")
    log.info("upload_original_only: %s -> %s", os.path.basename(source_path), key)
    return url, key
