import gzip
import json
from pathlib import Path

import cv2
import numpy as np

ASCII_CHARS = " .:-=+*#%@"
CELL_RATIO = 0.58  # Courier New Bold approx CELL_W / CELL_H
MAX_DURATION_SEC = 60.0


def convert_video_to_ascii_web(
    input_path: str,
    output_dir: str,
    mode: str = "color",
) -> dict:
    """
    Video ko pure live HTML5 canvas ke liye gzipped ASCII binary grid me convert karta hai.
    mode='bw'    -> Script 1 style (crisp monochrome grid, max 9000 cells)
    mode='color' -> Script 2 style (original RGB colors, max 7200 cells)
    """
    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)

    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError("Error: Cannot open video!")

    src_fps = float(cap.get(cv2.CAP_PROP_FPS) or 0.0)
    if not src_fps or np.isnan(src_fps) or src_fps <= 0:
        src_fps = 30.0

    total_frames = float(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0.0)
    est_duration = (total_frames / src_fps) if total_frames > 0 else 0.0

    ret, first_frame = cap.read()
    if not ret:
        cap.release()
        raise RuntimeError("No frames found in video!")

    h, w = first_frame.shape[:2]

    if mode == "bw":
        cols = 140
        max_cells = 9000
        target_fps = min(src_fps, 24.0 if est_duration <= 30 else 18.0)
    else:
        cols = 110
        max_cells = 7200
        if est_duration <= 20:
            target_fps = min(src_fps, 24.0)
        elif est_duration <= 40:
            target_fps = min(src_fps, 18.0)
        else:
            target_fps = min(src_fps, 14.0)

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
    frame = first_frame

    try:
        while ret:
            cur_time = frame_idx / src_fps
            frame_idx += 1

            if cur_time > MAX_DURATION_SEC:
                break

            target_time = next_sample_idx / target_fps
            if cur_time + 1e-6 >= target_time:
                while target_time <= cur_time + 1e-6:
                    next_sample_idx += 1
                    target_time = next_sample_idx / target_fps

                small = cv2.resize(frame, (cols, rows), interpolation=cv2.INTER_AREA)
                gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                raw_grays.append(gray)
                if mode == "color":
                    raw_rgbs.append(cv2.cvtColor(small, cv2.COLOR_BGR2RGB))

            ret, frame = cap.read()
    finally:
        cap.release()

    if not raw_grays:
        raise RuntimeError("No usable frames extracted from video!")

    # Fixed global contrast (5th-95th percentile) taaki brightness flicker na ho
    sample_count = min(len(raw_grays), 120)
    sample_positions = np.linspace(0, len(raw_grays) - 1, sample_count, dtype=int)
    stack = np.stack([raw_grays[i] for i in sample_positions], axis=0).astype(np.float32)
    lo = float(np.percentile(stack, 5))
    hi = float(np.percentile(stack, 95))
    if hi - lo < 1e-5:
        hi = lo + 1.0

    max_index = len(ASCII_CHARS) - 1
    frames_gz_path = out_path / "frames.bin.gz"

    with gzip.open(frames_gz_path, "wb", compresslevel=6) as gz:
        for i, gray in enumerate(raw_grays):
            norm = np.clip((gray.astype(np.float32) - lo) / (hi - lo), 0.0, 1.0)
            indices = (norm * max_index).astype(np.uint8)
            gz.write(indices.tobytes())

            if mode == "color":
                rgb = raw_rgbs[i]
                rgb_q = np.where(indices[:, :, None] > 0, rgb & 0xF8, 0).astype(np.uint8)
                gz.write(rgb_q[:, :, 0].tobytes())
                gz.write(rgb_q[:, :, 1].tobytes())
                gz.write(rgb_q[:, :, 2].tobytes())

    meta = {
        "mode": mode,
        "cols": cols,
        "rows": rows,
        "fps": round(target_fps, 4),
        "frameCount": len(raw_grays),
        "duration": round(len(raw_grays) / target_fps, 4),
        "chars": ASCII_CHARS,
        "cellRatio": CELL_RATIO,
    }

    with open(out_path / "meta.json", "w", encoding="utf-8") as mf:
        json.dump(meta, mf)

    return meta