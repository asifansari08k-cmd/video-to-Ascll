import asyncio
import os
import re
import shutil
import threading
import uuid
from pathlib import Path

from flask import Flask, abort, render_template_string, send_from_directory
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
ALLOWED_FILES = {"meta.json", "frames.bin.gz", "audio.m4a"}

PENDING_JOBS: dict[str, dict[str, str]] = {}

web_app = Flask(__name__)

WATCH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no" />
  <title>ASCII Live</title>
  <style>
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    html, body {
      margin: 0;
      padding: 0;
      width: 100%;
      height: 100%;
      overflow: hidden;
      background: #000;
      color: #f5f5f5;
      font-family: "Courier New", "Liberation Mono", "DejaVu Sans Mono", monospace;
      user-select: none;
    }
    canvas {
      display: block;
      width: 100vw;
      height: 100dvh;
      background: #000;
      cursor: pointer;
    }
    #loader {
      position: fixed;
      inset: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #000;
      color: #cfcfcf;
      font-size: 13px;
      letter-spacing: 0.08em;
      pointer-events: none;
      transition: opacity 0.25s ease;
    }
    #loader.hidden { opacity: 0; }
    #hint {
      position: fixed;
      bottom: max(14px, env(safe-area-inset-bottom));
      left: 50%;
      transform: translateX(-50%);
      font-size: 11px;
      letter-spacing: 0.06em;
      color: rgba(255, 255, 255, 0.42);
      background: rgba(0, 0, 0, 0.45);
      padding: 4px 10px;
      border-radius: 999px;
      pointer-events: none;
      opacity: 0;
      transition: opacity 0.35s ease;
      white-space: nowrap;
    }
    #hint.show { opacity: 1; }
  </style>
</head>
<body>
  <canvas id="stage"></canvas>
  <div id="loader">initializing ascii_</div>
  <div id="hint"></div>

  <script>
    const VIDEO_ID = {{ video_id | tojson }};
  </script>
  {% raw %}
  <script>
    (function () {
      const FONT_FAMILY = '"Courier New", "Liberation Mono", "DejaVu Sans Mono", monospace';
      const INTRO_MS = 2300;
      const HOLD_MS = 280;

      const canvas = document.getElementById("stage");
      const ctx = canvas.getContext("2d", { alpha: false });
      const loader = document.getElementById("loader");
      const hint = document.getElementById("hint");

      let meta = null;
      let frameBytes = null;
      let cellCount = 0;
      let audio = null;
      let audioUnlocked = false;
      let soundOn = false;
      let hintTimer = null;

      let cssW = window.innerWidth;
      let cssH = window.innerHeight;
      let dpr = Math.min(window.devicePixelRatio || 1, 2);
      let fontPx = 10;
      let cellW = 6;
      let cellH = 10;
      let ox = 0;
      let oy = 0;

      let atlasCanvas = null;
      let atlasCellW = 1;
      let atlasCellH = 1;

      let particles = [];
      let introFrameIdx = 0;
      let phase = "load"; // load -> intro -> hold -> play
      let phaseStartMs = 0;
      let lastTapMs = 0;

      function showHint(text, autoHideMs) {
        if (!text) {
          hint.classList.remove("show");
          return;
        }
        hint.textContent = text;
        hint.classList.add("show");
        if (hintTimer) clearTimeout(hintTimer);
        if (autoHideMs > 0) {
          hintTimer = setTimeout(() => hint.classList.remove("show"), autoHideMs);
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
        actx.textBaseline = "top";
        actx.textAlign = "left";
        actx.fillStyle = "#f5f5f5";
        for (let i = 0; i < meta.chars.length; i++) {
          actx.fillText(meta.chars[i], i * aw, 0);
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

        const padX = Math.max(4, cssW * 0.015);
        const padY = Math.max(8, cssH * 0.02);
        const availW = Math.max(10, cssW - padX * 2);
        const availH = Math.max(10, cssH - padY * 2);

        const basePx = 100;
        ctx.font = `bold ${basePx}px ${FONT_FAMILY}`;
        const mW = ctx.measureText("M").width || 60;
        const widthPerPx = mW / basePx;
        const heightPerPx = widthPerPx / meta.cellRatio;

        fontPx = Math.max(3, Math.min(availW / (meta.cols * widthPerPx), availH / (meta.rows * heightPerPx)));
        ctx.font = `bold ${fontPx}px ${FONT_FAMILY}`;
        ctx.textBaseline = "top";
        ctx.textAlign = "left";

        cellW = ctx.measureText("M").width;
        cellH = cellW / meta.cellRatio;
        ox = (cssW - meta.cols * cellW) * 0.5;
        oy = (cssH - meta.rows * cellH) * 0.5;

        if (meta.mode === "bw") {
          buildGlyphAtlas();
        }

        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          p.tx = ox + p.col * cellW;
          p.ty = oy + p.row * cellH;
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
        const visible = [];
        const cols = meta.cols;

        for (let i = 0; i < cellCount; i++) {
          const idx = frameBytes[base + i];
          if (idx === 0) continue;
          const row = (i / cols) | 0;
          const col = i - row * cols;
          let r = 245, g = 245, b = 245;
          if (meta.mode === "color") {
            r = frameBytes[base + cellCount + i];
            g = frameBytes[base + cellCount * 2 + i];
            b = frameBytes[base + cellCount * 3 + i];
          }
          visible.push({ row, col, idx, r, g, b });
        }

        const maxParticles = meta.mode === "bw" ? 4200 : 2600;
        const step = visible.length > maxParticles ? visible.length / maxParticles : 1;
        const cx = cssW * 0.5;
        const cy = cssH * 0.5;
        const maxDist = Math.hypot(cx, cy) || 1;
        const out = [];

        for (let k = 0; k < visible.length; k += step) {
          const item = visible[Math.floor(k)];
          const sx = Math.random() * cssW;
          const sy = Math.random() * cssH;
          const tx = ox + item.col * cellW;
          const ty = oy + item.row * cellH;
          const dx = tx - sx;
          const dy = ty - sy;
          const len = Math.hypot(dx, dy) || 1;
          const distNorm = Math.hypot(tx - cx, ty - cy) / maxDist;

          out.push({
            row: item.row,
            col: item.col,
            sx,
            sy,
            tx,
            ty,
            nx: -dy / len,
            ny: dx / len,
            swirl: (Math.random() - 0.5) * Math.min(cssW, cssH) * 0.24,
            delay: Math.random() * 340 + distNorm * 220,
            dur: 1250 + Math.random() * 480,
            charIdx: item.idx,
            seed: Math.floor(Math.random() * 1000),
            r: item.r,
            g: item.g,
            b: item.b,
            colorCss: `rgb(${item.r},${item.g},${item.b})`,
          });
        }
        return out;
      }

      function randomizeParticleStarts() {
        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          p.sx = Math.random() * cssW;
          p.sy = Math.random() * cssH;
          const dx = p.tx - p.sx;
          const dy = p.ty - p.sy;
          const len = Math.hypot(dx, dy) || 1;
          p.nx = -dy / len;
          p.ny = dx / len;
          p.swirl = (Math.random() - 0.5) * Math.min(cssW, cssH) * 0.24;
        }
      }

      function drawFrame(frameIdx) {
        const base = frameOffset(frameIdx);
        const cols = meta.cols;
        const rows = meta.rows;
        const chars = meta.chars;

        if (meta.mode === "bw") {
          ctx.fillStyle = "#f5f5f5";
          for (let r = 0; r < rows; r++) {
            const rowOff = base + r * cols;
            let line = "";
            for (let c = 0; c < cols; c++) {
              line += chars[frameBytes[rowOff + c]];
            }
            ctx.fillText(line, ox, oy + r * cellH);
          }
          return;
        }

        const rOff = base + cellCount;
        const gOff = rOff + cellCount;
        const bOff = gOff + cellCount;

        for (let r = 0; r < rows; r++) {
          const rowStart = r * cols;
          const y = oy + r * cellH;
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
      }

      function renderIntro(elapsed) {
        ctx.fillStyle = "#000";
        ctx.fillRect(0, 0, cssW, cssH);

        // Soft reveal of complete locked frame during final 350ms
        if (elapsed > INTRO_MS - 350) {
          const alpha = Math.min(1, (elapsed - (INTRO_MS - 350)) / 350);
          ctx.save();
          ctx.globalAlpha = alpha;
          drawFrame(introFrameIdx);
          ctx.restore();
        }

        const numRandom = meta.chars.length - 1;
        const tick = Math.floor(elapsed / 75);

        for (let i = 0; i < particles.length; i++) {
          const p = particles[i];
          const t = Math.max(0, Math.min(1, (elapsed - p.delay) / p.dur));
          const eased = 1 - Math.pow(1 - t, 3);
          const arc = Math.sin(Math.PI * t) * p.swirl;
          const x = p.sx + (p.tx - p.sx) * eased + p.nx * arc;
          const y = p.sy + (p.ty - p.sy) * eased + p.ny * arc;

          const drawIdx =
            t < 0.72
              ? 1 + ((tick * 13 + p.seed) % numRandom)
              : p.charIdx;

          if (meta.mode === "bw" && atlasCanvas) {
            ctx.drawImage(
              atlasCanvas,
              drawIdx * atlasCellW,
              0,
              atlasCellW,
              atlasCellH,
              x,
              y,
              cellW,
              cellH
            );
          } else {
            ctx.fillStyle = t < 0.45 ? "#e5e5e5" : p.colorCss;
            ctx.fillText(meta.chars[drawIdx], x, y);
          }
        }
      }

      function startPlayback(now) {
        phase = "play";
        phaseStartMs = now;
        if (soundOn && audio) {
          audio.currentTime = 0;
          audio.play().catch(() => {});
        }
      }

      function replayIntro() {
        if (!meta || !frameBytes) return;
        if (audio) {
          audio.pause();
          audio.currentTime = 0;
        }
        randomizeParticleStarts();
        phase = "intro";
        phaseStartMs = performance.now();
      }

      function loop(now) {
        if (phase === "intro") {
          const elapsed = now - phaseStartMs;
          renderIntro(elapsed);
          if (elapsed >= INTRO_MS) {
            phase = "hold";
            phaseStartMs = now;
          }
        } else if (phase === "hold") {
          ctx.fillStyle = "#000";
          ctx.fillRect(0, 0, cssW, cssH);
          drawFrame(introFrameIdx);
          if (now - phaseStartMs >= HOLD_MS) {
            startPlayback(now);
          }
        } else if (phase === "play") {
          let t = (now - phaseStartMs) / 1000;
          if (soundOn && audio && !audio.paused && !audio.ended) {
            t = audio.currentTime;
          }
          if (t >= meta.duration) {
            phaseStartMs = now;
            t = 0;
            if (soundOn && audio) {
              audio.currentTime = 0;
              audio.play().catch(() => {});
            }
          }
          const frameIdx = Math.min(meta.frameCount - 1, Math.max(0, Math.floor(t * meta.fps)));
          ctx.fillStyle = "#000";
          ctx.fillRect(0, 0, cssW, cssH);
          drawFrame(frameIdx);
        }
        requestAnimationFrame(loop);
      }

      function toggleSound() {
        if (!audio) return;
        if (!audioUnlocked) {
          audioUnlocked = true;
          soundOn = true;
          if (phase === "play") {
            const elapsedSec = ((performance.now() - phaseStartMs) / 1000) % meta.duration;
            audio.currentTime = elapsedSec;
            audio.play().catch(() => {});
          } else {
            const pr = audio.play();
            if (pr && pr.then) {
              pr.then(() => {
                audio.pause();
                audio.currentTime = 0;
              }).catch(() => {});
            }
          }
          showHint("sound on", 1400);
          return;
        }
        soundOn = !soundOn;
        if (soundOn && phase === "play") {
          const elapsedSec = ((performance.now() - phaseStartMs) / 1000) % meta.duration;
          audio.currentTime = elapsedSec;
          audio.play().catch(() => {});
          showHint("sound on", 1400);
        } else {
          audio.pause();
          showHint("sound off", 1400);
        }
      }

      canvas.addEventListener("pointerdown", () => {
        const now = performance.now();
        if (now - lastTapMs < 300) {
          lastTapMs = 0;
          replayIntro();
          return;
        }
        lastTapMs = now;
        if (audio) toggleSound();
      });

      window.addEventListener("resize", resize);

      async function decodeFrames(buffer) {
        const bytes = new Uint8Array(buffer);
        // Check gzip magic bytes (0x1f 0x8b) so it works whether proxy decompresses or not
        if (bytes.length >= 2 && bytes[0] === 0x1f && bytes[1] === 0x8b) {
          const ds = new DecompressionStream("gzip");
          const stream = new Blob([bytes]).stream().pipeThrough(ds);
          const raw = await new Response(stream).arrayBuffer();
          return new Uint8Array(raw);
        }
        return bytes;
      }

      async function boot() {
        try {
          resize();
          const metaRes = await fetch(`/data/${VIDEO_ID}/meta.json`);
          if (!metaRes.ok) throw new Error("meta fetch failed");
          meta = await metaRes.json();
          cellCount = meta.cols * meta.rows;

          loader.textContent = "loading frames_";
          const frameRes = await fetch(`/data/${VIDEO_ID}/frames.bin.gz`);
          if (!frameRes.ok) throw new Error("frames fetch failed");
          const buf = await frameRes.arrayBuffer();
          frameBytes = await decodeFrames(buf);

          if (meta.hasAudio && meta.audioFile) {
            audio = new Audio(`/data/${VIDEO_ID}/${meta.audioFile}`);
            audio.preload = "auto";
            audio.loop = false;
            showHint("sound off · tap", 0);
          }

          resize();
          introFrameIdx = pickIntroFrame();
          particles = buildParticles(introFrameIdx);

          loader.classList.add("hidden");
          phase = "intro";
          phaseStartMs = performance.now();
          requestAnimationFrame(loop);
        } catch (err) {
          loader.textContent = "error loading ascii stream";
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

    if filename == "meta.json":
        mime = "application/json"
        conditional = False
    elif filename == "frames.bin.gz":
        mime = "application/octet-stream"
        conditional = False
    else:
        mime = "audio/mp4"
        conditional = True

    return send_from_directory(
        target_dir,
        filename,
        mimetype=mime,
        conditional=conditional,
        max_age=86400,
    )


def run_web_server():
    web_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Mujhe koi bhi video bhejo (20 MB se chhota).\n"
        "Main use live ASCII animation me convert karke ek direct open link de dunga!"
    )


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    media = message.video or message.document
    if media is None:
        return

    if media.file_size and media.file_size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            "Telegram Bot API par sirf 20 MB se chhoti files download ho sakti hain. "
            "Thoda chhota ya compressed video bhejo."
        )
        return

    status = await message.reply_text("Video download ho raha hai...")
    job_id = uuid.uuid4().hex[:8]
    input_path = UPLOAD_DIR / f"{job_id}.mp4"

    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=input_path)
    except Exception as exc:
        await status.edit_text(f"Download failed: {exc}")
        return

    PENDING_JOBS[job_id] = {
        "path": str(input_path),
        "user_id": str(update.effective_user.id),
    }

    keyboard = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("B&W ASCII (140 cols)", callback_data=f"bw:{job_id}"),
                InlineKeyboardButton("Colorful ASCII (110 cols)", callback_data=f"color:{job_id}"),
            ]
        ]
    )
    await status.edit_text("Style choose karo:", reply_markup=keyboard)


async def handle_style_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    await query.answer()

    mode, job_id = query.data.split(":", 1)
    job = PENDING_JOBS.get(job_id)
    if not job:
        await query.edit_message_text("Ye job expire ho gaya ya pehle hi process ho chuka hai.")
        return

    if job["user_id"] != str(query.from_user.id):
        await query.answer("Ye button aapke video ke liye nahi hai.", show_alert=True)
        return

    PENDING_JOBS.pop(job_id, None)
    input_path = job["path"]
    video_id = uuid.uuid4().hex[:10]
    output_dir = OUTPUT_DIR / video_id

    label = "B&W ASCII" if mode == "bw" else "Colorful ASCII"
    await query.edit_message_text(f"{label} live animation ban raha hai... thoda wait karo.")

    try:
        await asyncio.to_thread(
            convert_video_to_ascii_web, input_path, str(output_dir), mode
        )
    except Exception as exc:
        shutil.rmtree(output_dir, ignore_errors=True)
        await query.edit_message_text(f"Conversion error: {exc}")
        return
    finally:
        if os.path.exists(input_path):
            os.remove(input_path)

    watch_url = f"{BASE_URL}/watch/{video_id}"
    is_public_https = (
        BASE_URL.startswith("https://")
        and "localhost" not in BASE_URL
        and "127.0.0.1" not in BASE_URL
    )

    msg = f"Ready ({label})!\nLink: {watch_url}\n(Double-tap = intro replay, single tap = sound)"
    if is_public_https:
        btn = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open Live ASCII", url=watch_url)]]
        )
        await query.edit_message_text(msg, reply_markup=btn)
    else:
        await query.edit_message_text(msg)


def main() -> None:
    if not BOT_TOKEN:
        raise SystemExit("BOT_TOKEN missing hai.")

    server_thread = threading.Thread(target=run_web_server, daemon=True)
    server_thread.start()

    app = ApplicationBuilder().token(BOT_TOKEN).build()
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video)
    )
    app.add_handler(
        CallbackQueryHandler(handle_style_choice, pattern=r"^(bw|color):[a-f0-9]{8}$")
    )

    print(f"Bot running! Web server: {BASE_URL} (port {PORT})")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
