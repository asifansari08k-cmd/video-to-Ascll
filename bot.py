import asyncio
import os
import re
import shutil
import threading
import time
import uuid
from pathlib import Path

from flask import Flask, abort, render_template_string, send_from_directory
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, NetworkError, TelegramError, TimedOut
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ascii_converter import convert_video_to_ascii_web

BOT_TOKEN = (
    os.environ.get("BOT_TOKEN") or "8705372194:AAFAjU7P7GOwJvgvIF16xeuFr1OBTLOC3qY"
).strip()
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

UPLOAD_DIR = Path("uploads").resolve()
OUTPUT_DIR = Path("outputs").resolve()
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Standard Telegram Bot API limit (20 MB)
ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
ALLOWED_FILES = {"meta.json", "frames.bin.gz"}

PENDING_JOBS: dict[str, dict[str, str]] = {}

web_app = Flask(__name__)

WATCH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, minimum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <title>ASCII</title>
  <style>
    * {
      box-sizing: border-box;
      -webkit-tap-highlight-color: transparent;
      -webkit-user-select: none;
      user-select: none;
      -webkit-touch-callout: none;
    }
    html, body {
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: #000;
      overscroll-behavior: none;
      touch-action: none;
      position: fixed;
      inset: 0;
    }
    canvas {
      display: block;
      width: 100vw;
      height: 100dvh;
      background: #000;
      touch-action: none;
    }
  </style>
</head>
<body>
  <canvas id="stage"></canvas>

  <script>
    const VIDEO_ID = {{ video_id | tojson }};
  </script>
  {% raw %}
  <script>
    (function () {
      const FONT_FAMILY = '"Courier New", "Liberation Mono", "DejaVu Sans Mono", monospace';
      const AMBIENT_CHARS = ":-=+*#%@";

      // Block page zoom, context menu, text selection, drag, and save shortcuts
      document.addEventListener("contextmenu", (e) => e.preventDefault());
      document.addEventListener("selectstart", (e) => e.preventDefault());
      document.addEventListener("dragstart", (e) => e.preventDefault());
      document.addEventListener("dblclick", (e) => e.preventDefault());
      document.addEventListener(
        "wheel",
        (e) => {
          if (e.ctrlKey || e.metaKey) e.preventDefault();
        },
        { passive: false }
      );
      document.addEventListener(
        "touchstart",
        (e) => {
          if (e.touches.length > 1) e.preventDefault();
        },
        { passive: false }
      );
      document.addEventListener("touchmove", (e) => e.preventDefault(), { passive: false });
      document.addEventListener("gesturestart", (e) => e.preventDefault(), { passive: false });
      document.addEventListener("gesturechange", (e) => e.preventDefault(), { passive: false });
      document.addEventListener("gestureend", (e) => e.preventDefault(), { passive: false });
      document.addEventListener("keydown", (e) => {
        if ((e.ctrlKey || e.metaKey) && ["+", "-", "=", "0", "s", "S"].includes(e.key)) {
          e.preventDefault();
        }
      });

      const canvas = document.getElementById("stage");
      const ctx = canvas.getContext("2d", { alpha: false });

      let meta = null;
      let frameBytes = null;
      let cellCount = 0;

      let cssW = window.innerWidth;
      let cssH = window.innerHeight;
      let dpr = Math.min(window.devicePixelRatio || 1, 2);
      let fontPx = 10;
      let cellW = 6;
      let cellH = 10;
      let ox = 0;
      let oy = 0;
      let isTrueMono = true;

      let atlasCanvas = null;
      let atlasCellW = 1;
      let atlasCellH = 1;

      let ambient = [];
      let particles = [];
      let introFrameIdx = 0;
      let maxEndMs = 2000;
      let phase = "boot"; // boot -> intro -> play (continuous autoplay loop)
      let phaseStartMs = 0;
      let lastAmbientMs = performance.now();

      function spawnAmbient() {
        const count = Math.min(1200, Math.max(500, Math.floor((cssW * cssH) / 360)));
        ambient = new Array(count);
        for (let i = 0; i < count; i++) {
          ambient[i] = {
            x: Math.random() * cssW,
            y: Math.random() * cssH,
            vx: (Math.random() - 0.5) * 44,
            vy: (Math.random() - 0.5) * 44,
            seed: Math.floor(Math.random() * 1000),
          };
        }
      }

      function buildGlyphAtlas() {
        const aw = Math.max(2, Math.ceil(cellW * dpr));
        const ah = Math.max(2, Math.ceil(cellH * dpr));
        atlasCellW = aw;
        atlasCellH = ah;
        atlasCanvas = document.createElement("canvas");
        atlasCanvas.width = aw * meta.chars.length;
        atlasCanvas.height = ah;
        const actx = atlasCanvas.getContext("2d");
        actx.font = `bold ${fontPx * dpr}px ${FONT_FAMILY}`;
        actx.textBaseline = "middle";
        actx.textAlign = "center";
        actx.fillStyle = "#f5f5f5";
        for (let i = 1; i < meta.chars.length; i++) {
          actx.fillText(meta.chars[i], i * aw + aw * 0.5, ah * 0.5);
        }
      }

      function resize() {
        dpr = Math.min(window.devicePixelRatio || 1, 2);
        cssW = window.innerWidth;
        cssH = window.innerHeight;
        canvas.width = Math.max(1, Math.floor(cssW * dpr));
        canvas.height = Math.max(1, Math.floor(cssH * dpr));
        canvas.style.width = cssW + "px";
        canvas.style.height = cssH + "px";
        ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

        if (!meta) return;

        const padX = 2;
        const padY = 2;
        const availW = Math.max(10, cssW - padX * 2);
        const availH = Math.max(10, cssH - padY * 2);

        const basePx = 100;
        ctx.font = `bold ${basePx}px ${FONT_FAMILY}`;
        const mW = ctx.measureText("M").width || 60;
        const dotW = ctx.measureText(".").width;
        const atW = ctx.measureText("@").width;
        // Measure at 100px for reliable monospace detection across mobile fonts
        isTrueMono = Math.abs(dotW - atW) < 0.5;

        const widthPerPx = mW / basePx;
        const heightPerPx = widthPerPx / meta.cellRatio;

        fontPx = Math.max(
          2.5,
          Math.min(availW / (meta.cols * widthPerPx), availH / (meta.rows * heightPerPx))
        );
        ctx.font = `bold ${fontPx}px ${FONT_FAMILY}`;
        cellW = ctx.measureText("M").width;
        cellH = cellW / meta.cellRatio;
        ox = (cssW - meta.cols * cellW) * 0.5;
        oy = (cssH - meta.rows * cellH) * 0.5;

        if (meta.mode === "bw") {
          buildGlyphAtlas();
        }

        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          p.tx = ox + (p.col + 0.5) * cellW;
          p.ty = oy + (p.row + 0.5) * cellH;
        }
      }

      function frameOffset(frameIdx) {
        return meta.mode === "bw" ? frameIdx * cellCount : frameIdx * cellCount * 4;
      }

      function countVisibleCells(frameIdx) {
        const base = frameOffset(frameIdx);
        let cnt = 0;
        for (let i = 0; i < cellCount; i++) {
          if (frameBytes[base + i] > 0) cnt++;
        }
        return cnt;
      }

      function pickIntroFrame() {
        const limit = Math.min(meta.frameCount, Math.max(10, Math.floor(meta.frameCount * 0.12)));
        let best = 0;
        let bestCount = -1;
        for (let f = 0; f < limit; f++) {
          const cnt = countVisibleCells(f);
          if (cnt >= 120) return f;
          if (cnt > bestCount) {
            bestCount = cnt;
            best = f;
          }
        }
        return best;
      }

      function buildParticles(frameIdx) {
        const base = frameOffset(frameIdx);
        const cols = meta.cols;
        const cx = cssW * 0.5;
        const cy = cssH * 0.5;
        const maxDist = Math.hypot(cx, cy) || 1;

        const out = [];
        let maxEnd = 0;
        let ambIdx = 0;

        for (let i = 0; i < cellCount; i++) {
          const idx = frameBytes[base + i];
          if (idx === 0) continue;

          const row = (i / cols) | 0;
          const col = i - row * cols;

          let sx, sy;
          if (ambIdx < ambient.length) {
            sx = ambient[ambIdx].x;
            sy = ambient[ambIdx].y;
            ambIdx++;
          } else {
            sx = Math.random() * cssW;
            sy = Math.random() * cssH;
          }

          const tx = ox + (col + 0.5) * cellW;
          const ty = oy + (row + 0.5) * cellH;
          const distNorm = Math.hypot(tx - cx, ty - cy) / maxDist;

          const isMainSwirl = Math.random() < 0.85;
          const swirlAngle = (isMainSwirl ? 1 : -0.45) * (0.45 + Math.random() * 0.8);
          const pullStrength = 0.28 + Math.random() * 0.24;

          const delay = Math.random() * 200 + distNorm * 140;
          const dur = 1350 + Math.random() * 350;
          if (delay + dur > maxEnd) maxEnd = delay + dur;

          let r = 245, g = 245, b = 245;
          if (meta.mode === "color") {
            r = frameBytes[base + cellCount + i];
            g = frameBytes[base + cellCount * 2 + i];
            b = frameBytes[base + cellCount * 3 + i];
          }

          out.push({
            row,
            col,
            sx,
            sy,
            tx,
            ty,
            swirlAngle,
            pullStrength,
            delay,
            dur,
            charIdx: idx,
            seed: Math.floor(Math.random() * 1000),
            phase: Math.random() * Math.PI * 2,
            colorCss: `rgb(${r},${g},${b})`,
          });
        }

        maxEndMs = maxEnd > 0 ? maxEnd : 2000;
        return out;
      }

      function renderAmbient(now) {
        const dt = Math.min(0.05, Math.max(0, (now - lastAmbientMs) / 1000));
        lastAmbientMs = now;
        const tick = Math.floor(now / 85);

        ctx.fillStyle = "#000";
        ctx.fillRect(0, 0, cssW, cssH);
        ctx.font = `bold 8px ${FONT_FAMILY}`;
        ctx.textAlign = "center";
        ctx.textBaseline = "middle";
        ctx.fillStyle = "#ededed";

        for (let i = 0; i < ambient.length; i++) {
          const a = ambient[i];
          a.x += a.vx * dt;
          a.y += a.vy * dt;
          if (a.x < 0) a.x += cssW;
          else if (a.x > cssW) a.x -= cssW;
          if (a.y < 0) a.y += cssH;
          else if (a.y > cssH) a.y -= cssH;
          const ch = AMBIENT_CHARS[(tick * 7 + a.seed) % AMBIENT_CHARS.length];
          ctx.fillText(ch, a.x, a.y);
        }
      }

      function renderIntro(elapsed) {
        ctx.fillStyle = "#000";
        ctx.fillRect(0, 0, cssW, cssH);

        const cx = cssW * 0.5;
        const cy = cssH * 0.5;
        const numRandom = meta.chars.length - 1;
        const tick = Math.floor(elapsed / 70);
        const halfW = cellW * 0.5;
        const halfH = cellH * 0.5;

        if (meta.mode === "color") {
          ctx.font = `bold ${fontPx}px ${FONT_FAMILY}`;
          ctx.textAlign = "center";
          ctx.textBaseline = "middle";
        }

        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          const t = Math.max(0, Math.min(1, (elapsed - p.delay) / p.dur));

          let x, y;
          if (t >= 1) {
            x = p.tx;
            y = p.ty;
          } else {
            const e = t < 0.5 ? 4 * t * t * t : 1 - Math.pow(-2 * t + 2, 3) / 2;
            const pulse = Math.sin(Math.PI * t);
            const inv = 1 - t;

            x = p.sx + (p.tx - p.sx) * e;
            y = p.sy + (p.ty - p.sy) * e;

            // Gentle inward pull creates a dense swirling cluster before locking into shape
            const pull = pulse * pulse * p.pullStrength;
            x += (cx - x) * pull;
            y += (cy - y) * pull;

            const angle = pulse * p.swirlAngle;
            const dx = x - cx;
            const dy = y - cy;
            const ca = Math.cos(angle);
            const sa = Math.sin(angle);
            x = cx + dx * ca - dy * sa;
            y = cy + dx * sa + dy * ca;

            const jitter = inv * inv * 11;
            x += Math.sin(elapsed * 0.014 + p.phase) * jitter;
            y += Math.cos(elapsed * 0.016 + p.phase * 1.3) * jitter;
          }

          const drawIdx =
            t < 0.72
              ? 1 + ((tick * 11 + p.seed) % numRandom)
              : p.charIdx;

          if (meta.mode === "bw" && atlasCanvas) {
            ctx.drawImage(
              atlasCanvas,
              drawIdx * atlasCellW,
              0,
              atlasCellW,
              atlasCellH,
              x - halfW,
              y - halfH,
              cellW,
              cellH
            );
          } else {
            ctx.fillStyle = t < 0.48 ? "#f2f2f2" : p.colorCss;
            ctx.fillText(meta.chars[drawIdx], x, y);
          }
        }
      }

      function drawFrame(frameIdx) {
        const base = frameOffset(frameIdx);
        const cols = meta.cols;
        const rows = meta.rows;
        const chars = meta.chars;

        if (meta.mode === "bw") {
          if (isTrueMono) {
            ctx.font = `bold ${fontPx}px ${FONT_FAMILY}`;
            ctx.textAlign = "left";
            ctx.textBaseline = "middle";
            ctx.fillStyle = "#f5f5f5";
            for (let r = 0; r < rows; r++) {
              const rowOff = base + r * cols;
              let line = "";
              let hasInk = false;
              for (let c = 0; c < cols; c++) {
                const idx = frameBytes[rowOff + c];
                if (idx > 0) hasInk = true;
                line += chars[idx];
              }
              if (hasInk) {
                ctx.fillText(line, ox, oy + (r + 0.5) * cellH);
              }
            }
          } else if (atlasCanvas) {
            for (let r = 0; r < rows; r++) {
              const rowOff = base + r * cols;
              const y = oy + r * cellH;
              for (let c = 0; c < cols; c++) {
                const idx = frameBytes[rowOff + c];
                if (idx === 0) continue;
                ctx.drawImage(
                  atlasCanvas,
                  idx * atlasCellW,
                  0,
                  atlasCellW,
                  atlasCellH,
                  ox + c * cellW,
                  y,
                  cellW,
                  cellH
                );
              }
            }
          }
          return;
        }

        const rOff = base + cellCount;
        const gOff = rOff + cellCount;
        const bOff = gOff + cellCount;

        ctx.font = `bold ${fontPx}px ${FONT_FAMILY}`;
        ctx.textBaseline = "middle";

        if (isTrueMono) {
          ctx.textAlign = "left";
          for (let r = 0; r < rows; r++) {
            const rowStart = r * cols;
            const y = oy + (r + 0.5) * cellH;
            let c = 0;
            while (c < cols) {
              const i = rowStart + c;
              const idx = frameBytes[base + i];
              if (idx === 0) {
                c++;
                continue;
              }
              const cr = frameBytes[rOff + i];
              const cg = frameBytes[gOff + i];
              const cb = frameBytes[bOff + i];
              let run = chars[idx];
              const startC = c;
              c++;
              while (c < cols) {
                const ni = rowStart + c;
                const nIdx = frameBytes[base + ni];
                if (
                  nIdx === 0 ||
                  frameBytes[rOff + ni] !== cr ||
                  frameBytes[gOff + ni] !== cg ||
                  frameBytes[bOff + ni] !== cb
                ) {
                  break;
                }
                run += chars[nIdx];
                c++;
              }
              ctx.fillStyle = `rgb(${cr},${cg},${cb})`;
              ctx.fillText(run, ox + startC * cellW, y);
            }
          }
        } else {
          ctx.textAlign = "center";
          for (let r = 0; r < rows; r++) {
            const rowStart = r * cols;
            const y = oy + (r + 0.5) * cellH;
            for (let c = 0; c < cols; c++) {
              const i = rowStart + c;
              const idx = frameBytes[base + i];
              if (idx === 0) continue;
              ctx.fillStyle = `rgb(${frameBytes[rOff + i]},${frameBytes[gOff + i]},${frameBytes[bOff + i]})`;
              ctx.fillText(chars[idx], ox + (c + 0.5) * cellW, y);
            }
          }
        }
      }

      function loop(now) {
        if (phase === "boot") {
          renderAmbient(now);
        } else if (phase === "intro") {
          const elapsed = now - phaseStartMs;
          renderIntro(elapsed);
          if (elapsed >= maxEndMs) {
            phase = "play";
            phaseStartMs = now;
          }
        } else if (phase === "play") {
          const elapsedSec = (now - phaseStartMs) / 1000;
          const startOffsetSec = introFrameIdx / meta.fps;
          const t = (startOffsetSec + elapsedSec) % meta.duration;
          const frameIdx = Math.min(meta.frameCount - 1, Math.max(0, Math.floor(t * meta.fps)));
          ctx.fillStyle = "#000";
          ctx.fillRect(0, 0, cssW, cssH);
          drawFrame(frameIdx);
        }
        requestAnimationFrame(loop);
      }

      window.addEventListener("resize", resize);

      async function decodeFrames(buffer) {
        const bytes = new Uint8Array(buffer);
        if (bytes.length >= 2 && bytes[0] === 0x1f && bytes[1] === 0x8b) {
          const ds = new DecompressionStream("gzip");
          const stream = new Blob([bytes]).stream().pipeThrough(ds);
          const raw = await new Response(stream).arrayBuffer();
          return new Uint8Array(raw);
        }
        return bytes;
      }

      async function boot() {
        resize();
        spawnAmbient();
        requestAnimationFrame(loop);

        try {
          const metaRes = await fetch(`/data/${VIDEO_ID}/meta.json`);
          if (!metaRes.ok) throw new Error("Failed to load metadata");
          meta = await metaRes.json();
          cellCount = meta.cols * meta.rows;

          const frameRes = await fetch(`/data/${VIDEO_ID}/frames.bin.gz`);
          if (!frameRes.ok) throw new Error("Failed to load frames");
          const buf = await frameRes.arrayBuffer();
          frameBytes = await decodeFrames(buf);

          resize();
          introFrameIdx = pickIntroFrame();
          particles = buildParticles(introFrameIdx);

          phase = "intro";
          phaseStartMs = performance.now();
        } catch (err) {
          console.error(err);
        }
      }

      boot();
    })();
  </script>
  {% endraw %}
</body>
</html>
"""


@web_app.get("/watch/<video_id>")
def watch_video(video_id: str):
    if not ID_PATTERN.match(video_id):
        abort(404)
    if not (OUTPUT_DIR / video_id / "meta.json").exists():
        abort(404)
    return render_template_string(WATCH_TEMPLATE, video_id=video_id)


@web_app.get("/data/<video_id>/<filename>")
def serve_data(video_id: str, filename: str):
    if not ID_PATTERN.match(video_id) or filename not in ALLOWED_FILES:
        abort(404)
    target_dir = OUTPUT_DIR / video_id
    if not (target_dir / filename).exists():
        abort(404)

    mime = "application/json" if filename == "meta.json" else "application/octet-stream"
    return send_from_directory(
        target_dir,
        filename,
        mimetype=mime,
        conditional=False,
        max_age=86400,
    )


def run_web_server():
    web_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


async def safe_answer(query, text: str | None = None, show_alert: bool = False) -> None:
    try:
        await query.answer(text=text, show_alert=show_alert)
    except (TimedOut, NetworkError, BadRequest):
        pass


async def safe_edit(
    message,
    text: str,
    reply_markup=None,
    fallback_chat_id: int | None = None,
    bot=None,
) -> None:
    if message is not None:
        for attempt in range(3):
            try:
                await message.edit_text(text, reply_markup=reply_markup)
                return
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    return
                break
            except (TimedOut, NetworkError):
                if attempt < 2:
                    await asyncio.sleep(1.2 * (attempt + 1))

    if bot is not None and fallback_chat_id is not None:
        try:
            await bot.send_message(
                chat_id=fallback_chat_id,
                text=text,
                reply_markup=reply_markup,
            )
        except TelegramError as exc:
            print(f"Failed to send fallback message: {exc}")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "Send me any video (under 20 MB).\n"
        "I will convert it into a live autoplay ASCII animation and send you a direct link."
    )


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None:
        return
    media = message.video or message.document
    if media is None:
        return

    if media.file_size and media.file_size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            "Telegram Bot API only allows downloading files under 20 MB. "
            "Please send a smaller or compressed video."
        )
        return

    status = None
    try:
        status = await message.reply_text("Downloading video...")
    except (TimedOut, NetworkError):
        pass

    job_id = uuid.uuid4().hex[:8]
    input_path = UPLOAD_DIR / f"{job_id}.mp4"

    downloaded = False
    last_exc: Exception | None = None
    for attempt in range(2):
        try:
            tg_file = await context.bot.get_file(media.file_id)
            await tg_file.download_to_drive(custom_path=input_path)
            downloaded = True
            break
        except (TimedOut, NetworkError) as exc:
            last_exc = exc
            if attempt == 0:
                await asyncio.sleep(1.5)
        except Exception as exc:
            last_exc = exc
            break

    if not downloaded:
        await safe_edit(
            status,
            f"Download failed: {last_exc}",
            fallback_chat_id=message.chat_id,
            bot=context.bot,
        )
        return

    PENDING_JOBS[job_id] = {
        "path": str(input_path),
        "user_id": str(update.effective_user.id),
    }

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("B&W ASCII", callback_data=f"bw:{job_id}"),
                InlineKeyboardButton("Color ASCII", callback_data=f"color:{job_id}"),
            ]
        ]
    )
    await safe_edit(
        status,
        "Choose a style:",
        reply_markup=keyboard,
        fallback_chat_id=message.chat_id,
        bot=context.bot,
    )


async def handle_style_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return

    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else query.from_user.id

    mode, job_id = query.data.split(":", 1)
    job = PENDING_JOBS.get(job_id)
    if not job:
        await safe_edit(
            query.message,
            "This job has expired or has already been processed.",
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return

    if job["user_id"] != str(query.from_user.id):
        await safe_answer(query, "This button is not for your video.", show_alert=True)
        return

    PENDING_JOBS.pop(job_id, None)
    input_path = job["path"]
    video_id = uuid.uuid4().hex[:10]
    output_dir = OUTPUT_DIR / video_id

    label = "B&W ASCII" if mode == "bw" else "Color ASCII"
    await safe_edit(
        query.message,
        f"Converting to {label}... please wait.",
        fallback_chat_id=chat_id,
        bot=context.bot,
    )

    t0 = time.perf_counter()
    try:
        meta = await asyncio.to_thread(
            convert_video_to_ascii_web, input_path, str(output_dir), mode
        )
    except Exception as exc:
        shutil.rmtree(output_dir, ignore_errors=True)
        await safe_edit(
            query.message,
            f"Conversion error: {exc}",
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return
    finally:
        if os.path.exists(input_path):
            os.remove(input_path)

    elapsed = time.perf_counter() - t0
    print(
        f"Converted {video_id} ({label}): {meta['cols']}x{meta['rows']}, "
        f"{meta['frameCount']} frames, {meta['sizeKB']} KB in {elapsed:.2f}s"
    )

    watch_url = f"{BASE_URL}/watch/{video_id}"
    is_public_https = (
        BASE_URL.startswith("https://")
        and "localhost" not in BASE_URL
        and "127.0.0.1" not in BASE_URL
    )

    msg = f"Ready ({label})!\n{watch_url}"
    reply_markup = (
        InlineKeyboardMarkup([[InlineKeyboardButton("Open ASCII", url=watch_url)]])
        if is_public_https
        else None
    )
    await safe_edit(
        query.message,
        msg,
        reply_markup=reply_markup,
        fallback_chat_id=chat_id,
        bot=context.bot,
    )


async def error_handler(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    print(f"Telegram error: {context.error}")


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN is missing.")

    server_thread = threading.Thread(target=run_web_server, daemon=True)
    server_thread.start()

    app = (
        ApplicationBuilder()
        .token(BOT_TOKEN)
        .connect_timeout(30.0)
        .read_timeout(30.0)
        .write_timeout(30.0)
        .media_write_timeout(60.0)
        .pool_timeout(10.0)
        .get_updates_connect_timeout(30.0)
        .get_updates_read_timeout(30.0)
        .get_updates_write_timeout(30.0)
        .get_updates_pool_timeout(10.0)
        .concurrent_updates(True)
        .build()
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video)
    )
    app.add_handler(
        CallbackQueryHandler(handle_style_choice, pattern=r"^(bw|color):[a-f0-9]{8}$")
    )
    app.add_error_handler(error_handler)

    print(f"Bot running! Web server: {BASE_URL} (port {PORT})")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()