import gzip
import json
import os
import subprocess
from pathlib import Path

import cv2
import numpy as np

ASCII_CHARS = " .:-=+*#%@"
CELL_RATIO = 0.58  # Approximate Courier New Bold CELL_W / CELL_H
MAX_DURATION_SEC = 60.0


def _has_audio_stream(video_path: str) -> bool:
    try:
        res = subprocess.run(
            [
                "ffprobe",
                "-v", "error",
                "-select_streams", "a:0",
                "-show_entries", "stream=codec_type",
                "-of", "csv=p=0",
                video_path,
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        return res.returncode == 0 and "audio" in res.stdout.lower()
    except Exception:
        return False


def _extract_audio(input_path: str, audio_path: str, duration_sec: float) -> bool:
    if not _has_audio_stream(input_path):
        print("No audio stream detected in input video.")
        return False

    res = subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loglevel", "error",
            "-i", input_path,
            "-map", "0:a:0",
            "-vn",
            "-t", f"{duration_sec:.4f}",
            "-c:a", "aac",
            "-b:a", "96k",
            "-ac", "2",
            "-ar", "44100",
            "-movflags", "+faststart",
            audio_path,
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    ok = res.returncode == 0 and os.path.exists(audio_path) and os.path.getsize(audio_path) > 0
    if not ok:
        print(f"Audio extraction failed (rc={res.returncode}): {res.stderr.strip()}")
        if os.path.exists(audio_path):
            try:
                os.remove(audio_path)
            except OSError:
                pass
    return ok


def convert_video_to_ascii_web(
    input_path: str,
    output_dir: str,
    mode: str = "color",
) -> dict:
    """
    Convert a video into a gzipped ASCII binary grid plus optional AAC audio
    for live HTML5 canvas playback.
    mode='bw'    -> Crisp monochrome grid (up to 5200 cells)
    mode='color' -> Original RGB color grid (up to 4000 cells)
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError("Error: Cannot open video.")

    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    if not src_fps or np.isnan(src_fps) or src_fps <= 0:
        src_fps = 30.0

    total_frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
    est_duration = (total_frames / src_fps) if total_frames > 0 else 0.0

    ret, first_frame = cap.read()
    if not ret:
        cap.release()
        raise RuntimeError("No frames found in video.")

    h, w = first_frame.shape[:2]

    if mode == "bw":
        cols = 130
        max_cells = 5200
        if est_duration <= 20:
            target_fps = min(src_fps, 20.0)
        elif est_duration <= 40:
            target_fps = min(src_fps, 16.0)
        else:
            target_fps = min(src_fps, 14.0)
    else:
        cols = 104
        max_cells = 4000
        if est_duration <= 20:
            target_fps = min(src_fps, 18.0)
        elif est_duration <= 40:
            target_fps = min(src_fps, 15.0)
        else:
            target_fps = min(src_fps, 12.0)

    target_fps = max(1.0, float(target_fps))

    rows = max(1, int(cols * (h / w) * CELL_RATIO))
    if cols * rows > max_cells:
        scale = (max_cells / float(cols * rows)) ** 0.5
        cols = max(32, int(cols * scale))
        rows = max(16, int(cols * (h / w) * CELL_RATIO))

    raw_grays: list[np.ndarray] = []
    raw_rgbs: list[np.ndarray] = []

    frame_idx = 0
    next_sample_idx = 0

    try:
        while True:
            cur_time = frame_idx / src_fps
            frame_idx += 1

            if cur_time > MAX_DURATION_SEC:
                break

            target_time = next_sample_idx / target_fps
            if cur_time + 1e-6 >= target_time:
                while target_time <= cur_time + 1e-6:
                    next_sample_idx += 1
                    target_time = next_sample_idx / target_fps

                if frame_idx == 1:
                    frame = first_frame
                else:
                    ok, frame = cap.retrieve()
                    if not ok or frame is None:
                        break

                small = cv2.resize(frame, (cols, rows), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                raw_grays.append(gray)
                if mode == "color":
                    raw_rgbs.append(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))

            if not cap.grab():
                break
    finally:
        cap.release()

    if not raw_grays:
        raise RuntimeError("No usable frames extracted from video.")

    # Fixed global contrast (5th-95th percentile) to prevent brightness flicker
    sample_count = min(len(raw_grays), 60)
    sample_positions = np.linspace(0, len(raw_grays) - 1, sample_count, dtype=int)
    stack = np.stack([raw_grays[i] for i in sample_positions], axis=0)
    lo = float(np.percentile(stack, 5))
    hi = float(np.percentile(stack, 95))
    if hi - lo < 1e-5:
        hi = lo + 1.0

    inv_range = 1.0 / (hi - lo)
    max_index = len(ASCII_CHARS) - 1
    frames_gz_path = out_path / "frames.bin.gz"

    with gzip.open(frames_gz_path, "wb", compresslevel=3) as gz:
        for i, gray in enumerate(raw_grays):
            norm = np.clip((gray.astype(np.float32) - lo) * inv_range, 0.0, 1.0)
            indices = (norm * max_index).astype(np.uint8)

            if mode == "bw":
                gz.write(indices.tobytes())
            else:
                rgb = raw_rgbs[i]
                # 4-bit per channel preserves pure white (#ffffff) while shrinking payload
                rgb_q = (rgb & 0xF0) | (rgb >> 4)
                rgb_q = np.where(indices[:, :, None] > 0, rgb_q, 0).astype(np.uint8)
                gz.write(
                    b"".join(
                        (
                            indices.tobytes(),
                            rgb_q[:, :, 0].tobytes(),
                            rgb_q[:, :, 1].tobytes(),
                            rgb_q[:, :, 2].tobytes(),
                        )
                    )
                )

    clip_duration = len(raw_grays) / target_fps
    audio_file = "audio.m4a"
    audio_path = out_path / audio_file
    has_audio = _extract_audio(input_path, str(audio_path), clip_duration)

    total_bytes = frames_gz_path.stat().st_size
    if has_audio:
        total_bytes += audio_path.stat().st_size

    meta = {
        "mode": mode,
        "cols": cols,
        "rows": rows,
        "fps": round(target_fps, 4),
        "frameCount": len(raw_grays),
        "duration": round(clip_duration, 4),
        "chars": ASCII_CHARS,
        "cellRatio": CELL_RATIO,
        "hasAudio": has_audio,
        "audioFile": audio_file if has_audio else None,
        "sizeKB": round(total_bytes / 1024.0, 1),
    }

    with open(out_path / "meta.json", "w", encoding="utf-8") as mf:
        json.dump(meta, mf)

    return meta