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

# Content-dependent levers; off by default because mirroring breaks text
# and full mono is a strong style change.
SPOOF_MIRROR_PROB = float(os.environ.get("SPOOF_MIRROR_PROB", "0"))
SPOOF_MONO_PROB = float(os.environ.get("SPOOF_MONO_PROB", "0"))

DATA_DIR = os.environ.get("REELSHIFT_DATA_DIR", ".")
SOURCES_DIR = os.path.join(DATA_DIR, "state", "sources")
os.makedirs(SOURCES_DIR, exist_ok=True)


def add_source_video(local_input_path):
    if not os.path.exists(local_input_path):
        raise FileNotFoundError(local_input_path)

    new_name = f"src_{uuid.uuid4().hex}.mp4"
    new_path = os.path.join(SOURCES_DIR, new_name)
    shutil.move(local_input_path, new_path)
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
    assignments = []
    for account_idx in range(num_accounts):
        for post_num in range(1, ppa + 1):
            video_idx = (account_idx + post_num - 1) % num_videos
            assignments.append((account_idx, post_num, video_idx))
    return assignments


def _probe(path):
    """Return even width/height, duration and audio presence via ffprobe."""
    cmd = [
        "ffprobe", "-v", "quiet", "-print_format", "json",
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


def _random_params(rng):
    reverb_on = rng.random() < 0.5
    pitch = round(rng.uniform(0.97, 1.03), 4)
    return {
        "zoom": round(rng.uniform(1.06, 1.11), 4),
        "crop_w_px": rng.randint(70, 180),
        "crop_h_px": rng.randint(70, 180),
        "crop_x": rng.randint(0, 180),
        "crop_y": rng.randint(0, 180),
        "rotate_deg": round(rng.uniform(-2.5, 2.5), 2),
        "brightness": round(rng.uniform(-0.06, 0.06), 4),
        "saturation": round(rng.uniform(0.86, 1.14), 4),
        "hue_deg": round(rng.uniform(-7, 7), 2),
        "noise": rng.randint(5, 9),
        "noise_seed": rng.randint(0, 2 ** 31 - 1),
        "fps": rng.choice(FPS_CHOICES),
        "target_trim": round(rng.uniform(SPOOF_TARGET_TRIM_MIN, SPOOF_TARGET_TRIM_MAX), 3),
        "trim_split": round(rng.uniform(0.35, 0.65), 3),
        "speed": round(rng.uniform(0.97, 1.03), 4),
        "dim_jitter_w": rng.choice([0, 2]),
        "dim_jitter_h": rng.choice([0, 2]),
        "mirror": rng.random() < SPOOF_MIRROR_PROB,
        "mono": rng.random() < SPOOF_MONO_PROB,
        "unsharp": rng.random() < 0.5,
        "creation_time": _spoof_creation_time(rng),
        "pitch": pitch,
        "tempo_comp": round(1.0 / pitch, 4),
        "tempo": round(rng.uniform(0.98, 1.02), 4),
        "eq_freq": rng.randint(200, 800),
        "eq_gain": rng.randint(-3, 3),
        "reverb": reverb_on,
        "gop": rng.randint(30, 60),
    }


def _build_filters(params, width, height, duration, has_audio):
    W, H = width, height
    z = params["zoom"]
    speed = params["speed"]

    cw = min(params["crop_w_px"], max(2, W - 2))
    ch = min(params["crop_h_px"], max(2, H - 2))
    crop_w, crop_h = W - cw, H - ch
    crop_w -= crop_w % 2
    crop_h -= crop_h % 2
    crop_w = max(2, crop_w)
    crop_h = max(2, crop_h)
    cx = min(params["crop_x"], max(0, W - crop_w))
    cy = min(params["crop_y"], max(0, H - crop_h))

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
        trim_end = actual_trim - trim_start
        expect_dur = out_dur / speed
    else:
        out_dur = 0.0
        trim_start = 0.0
        trim_end = 0.0
        expect_dur = 0.0
    params["trim_start"] = round(trim_start, 3)
    params["trim_end"] = round(trim_end, 3)

    vf_parts = [
        f"scale=iw*{z}:ih*{z}",
        f"crop={W}:{H}",
        f"crop={crop_w}:{crop_h}:{cx}:{cy}",
        f"scale={out_w}:{out_h}",
        f"rotate={params['rotate_deg']}*PI/180:fillcolor=black",
    ]
    if params["mirror"]:
        vf_parts.append("hflip")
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


def make_variant(source_path, output_dir):
    output_filename = f"var_{uuid.uuid4().hex}.mp4"
    output_path = os.path.join(output_dir, output_filename)

    src = _probe(source_path)
    if src["duration"] and src["duration"] < 1.5:
        raise RuntimeError(f"source too short ({src['duration']:.2f}s), need >= 1.5s")

    rng = random.Random()
    params = _random_params(rng)
    vf, af, trim_start, expect_dur = _build_filters(
        params, src["width"], src["height"], src["duration"], src["has_audio"])

    cmd = [
        "ffmpeg", "-y", "-nostdin", "-loglevel", "error",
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
        "-movflags", "+faststart",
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
