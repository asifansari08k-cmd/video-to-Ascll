import os
import subprocess
import tempfile
import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

ASCII_CHARS = " .:-=+*#%@"

FONT_CANDIDATES = [
    "C:/Windows/Fonts/courbd.ttf",  # Windows: Courier New Bold
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",  # Linux
]


def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in FONT_CANDIDATES:
        if os.path.exists(path):
            return ImageFont.truetype(path, size=size)
    return ImageFont.load_default(size=size)


def _build_glyph_atlas(font, chars: str):
    ascent, descent = font.getmetrics()
    cell_w = max(1, int(round(font.getlength("A"))))
    cell_h = max(1, ascent + descent)

    glyphs = []
    for ch in chars:
        img = Image.new("L", (cell_w, cell_h), 0)
        draw = ImageDraw.Draw(img)
        draw.text((0, 0), ch, fill=255, font=font)
        glyphs.append(np.asarray(img, dtype=np.float32) / 255.0)

    return np.stack(glyphs, axis=0), cell_w, cell_h


def convert_video_to_ascii(
    input_path: str,
    output_path: str,
    mode: str = "color",
) -> None:
    """
    mode='bw'    -> Script 1 style (140 cols, Courier 10, normalized B&W)
    mode='color' -> Script 2 style (110 cols, Courier 9, original RGB colors)
    """
    if mode == "bw":
        cols = 140
        font_size = 10
    else:
        cols = 110
        font_size = 9

    font = _load_font(font_size)
    glyphs, cell_w, cell_h = _build_glyph_atlas(font, ASCII_CHARS)
    max_index = len(ASCII_CHARS) - 1

    cap = cv2.VideoCapture(input_path)
    if not cap.isOpened():
        raise RuntimeError("Error: Cannot open video!")

    fps = cap.get(cv2.CAP_PROP_FPS)
    if not fps or np.isnan(fps) or fps <= 0:
        fps = 30.0

    ret, frame = cap.read()
    if not ret:
        cap.release()
        raise RuntimeError("No frames found in video!")

    h, w = frame.shape[:2]
    rows = max(1, int(cols * h / w * cell_w / cell_h))

    # Even dimensions zaroori hain browser-compatible yuv420p MP4 ke liye
    raw_w = cols * cell_w
    raw_h = rows * cell_h
    out_w = max(2, (raw_w // 2) * 2)
    out_h = max(2, (raw_h // 2) * 2)

    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-loglevel", "error",
        "-f", "rawvideo",
        "-vcodec", "rawvideo",
        "-s", f"{out_w}x{out_h}",
        "-pix_fmt", "rgb24",
        "-r", f"{fps:.6f}",
        "-i", "-",
        "-i", input_path,
        "-map", "0:v:0",
        "-map", "1:a:0?",
        "-c:v", "libx264",
        "-pix_fmt", "yuv420p",
        "-crf", "23",
        "-c:a", "aac",
        "-b:a", "128k",
        "-movflags", "+faststart",
        "-shortest",
        output_path,
    ]

    with tempfile.TemporaryFile() as err_file:
        proc = subprocess.Popen(
            ffmpeg_cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=err_file,
        )

        try:
            while ret:
                if mode == "bw":
                    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
                    small_gray = cv2.resize(gray, (cols, rows))
                    small_gray = cv2.normalize(
                        small_gray, None, 0, 255, cv2.NORM_MINMAX
                    )
                    indices = np.clip(
                        (small_gray.astype(np.float32) / 255.0 * max_index).astype(np.int32),
                        0,
                        max_index,
                    )
                    masks = glyphs[indices]  # (rows, cols, cell_h, cell_w)
                    canvas = (
                        masks.transpose(0, 2, 1, 3)
                        .reshape(raw_h, raw_w)
                        * 255.0
                    ).astype(np.uint8)
                    frame_rgb = np.repeat(canvas[:, :, None], 3, axis=2)
                else:
                    small = cv2.resize(
                        frame, (cols, rows), interpolation=cv2.INTER_AREA
                    )
                    rgb = cv2.cvtColor(small, cv2.COLOR_BGR2RGB).astype(np.float32)
                    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
                    indices = np.clip(
                        (gray.astype(np.float32) / 255.0 * max_index).astype(np.int32),
                        0,
                        max_index,
                    )
                    masks = glyphs[indices]  # (rows, cols, cell_h, cell_w)
                    colored = masks[:, :, :, :, None] * rgb[:, :, None, None, :]
                    frame_rgb = (
                        colored.transpose(0, 2, 1, 3, 4)
                        .reshape(raw_h, raw_w, 3)
                        .astype(np.uint8)
                    )

                frame_rgb = frame_rgb[:out_h, :out_w]
                proc.stdin.write(frame_rgb.tobytes())
                ret, frame = cap.read()

        except BrokenPipeError:
            pass
        finally:
            cap.release()
            if proc.stdin:
                proc.stdin.close()
            proc.wait()

        if proc.returncode != 0:
            err_file.seek(0)
            err_msg = err_file.read().decode("utf-8", errors="ignore")
            raise RuntimeError(f"FFmpeg error: {err_msg or 'unknown error'}")