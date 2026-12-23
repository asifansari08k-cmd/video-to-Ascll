import asyncio
import io
import json
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from flask import Flask, abort, render_template_string, send_from_directory
from telegram import (
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaDocument,
    Update,
)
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


def _parse_chat_id(raw: str) -> str | int:
    val = raw.strip()
    if val.lstrip("-").isdigit():
        return int(val)
    return val


BOT_TOKEN = (
    os.environ.get("BOT_TOKEN") or "8705372194:AAFAjU7P7GOwJvgvIF16xeuFr1OBTLOC3qY"
).strip()
ADMIN_ID = int((os.environ.get("ADMIN_ID") or "8558656037").strip())
STORE_CHAT_ID = _parse_chat_id(os.environ.get("STORE_CHAT_ID") or "@filestoreing")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

INDEX_FILENAME = "ascii_index.json"
INDEX_CAPTION = "ASCII_STORE_INDEX"

UPLOAD_DIR = Path("uploads").resolve()
OUTPUT_DIR = Path("outputs").resolve()
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Exact Telegram Bot API getFile limit (20 MiB)
ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
REQUIRED_FILES = {"meta.json", "frames.bin.gz"}
ALLOWED_FILES = {"meta.json", "frames.bin.gz", "audio.m4a"}

PENDING_JOBS: dict[str, dict[str, str]] = {}
STORE_LOCK = asyncio.Lock()
_STORE_INDEX: dict[str, dict] = {}
_INDEX_MSG_ID: int | None = None
_INDEX_LOADED = False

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
    #tap-cue {
      position: fixed;
      left: 50%;
      top: 50%;
      transform: translate(-50%, -50%);
      color: rgba(255, 255, 255, 0.72);
      font-family: "Courier New", "Liberation Mono", "DejaVu Sans Mono", monospace;
      font-size: 13px;
      letter-spacing: 0.16em;
      text-transform: lowercase;
      pointer-events: none;
      opacity: 0;
      transition: opacity 0.2s ease;
      white-space: nowrap;
    }
    #tap-cue.show {
      opacity: 1;
      animation: cuePulse 1.8s ease-in-out infinite;
    }
    @keyframes cuePulse {
      0%, 100% { opacity: 0.42; }
      50% { opacity: 0.88; }
    }
  </style>
</head>
<body>
  <canvas id="stage"></canvas>
  <div id="tap-cue">tap anywhere</div>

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
      const tapCue = document.getElementById("tap-cue");

      let meta = null;
      let frameBytes = null;
      let framesReady = false;
      let cellCount = 0;

      // Web Audio API state (reliable unlock on mobile Chrome and Safari)
      let hasAudio = false;
      let audioCtx = null;
      let audioRawBytes = null;
      let audioBuffer = null;
      let audioSource = null;
      let audioStartCtxTime = 0;
      let audioStartOffset = 0;
      let audioSyncDur = 0;
      let decodingAudio = false;
      let decodeFailed = false;
      let audioFetchFailed = false;
      let fallbackAudio = null;
      let fallbackAudioStarted = false;

      let gateDismissed = false;
      let gestureBound = false;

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
      let activeOffsetSec = 0;
      let lastAmbientMs = performance.now();

      function showTapCue() {
        tapCue.classList.add("show");
      }

      function hideTapCue() {
        tapCue.classList.remove("show");
      }

      function attachGestureListeners() {
        if (gestureBound) return;
        gestureBound = true;
        window.addEventListener("pointerdown", onUserGesture, { capture: true, passive: true });
        window.addEventListener("touchend", onUserGesture, { capture: true, passive: true });
        window.addEventListener("click", onUserGesture, { capture: true, passive: true });
        window.addEventListener("keydown", onKeyGesture, { capture: true, passive: true });
      }

      function detachGestureListeners() {
        if (!gestureBound) return;
        gestureBound = false;
        window.removeEventListener("pointerdown", onUserGesture, true);
        window.removeEventListener("touchend", onUserGesture, true);
        window.removeEventListener("click", onUserGesture, true);
        window.removeEventListener("keydown", onKeyGesture, true);
      }

      function ensureAudioContext() {
        if (audioCtx) return audioCtx;
        const AudioCtx = window.AudioContext || window.webkitAudioContext;
        if (!AudioCtx) {
          decodeFailed = true;
          return null;
        }
        try {
          audioCtx = new AudioCtx();
          audioCtx.addEventListener("statechange", () => {
            if (!audioCtx || audioCtx.state !== "running") return;
            hideTapCue();
            if (!gateDismissed) {
              gateDismissed = true;
              maybeStartIntro();
            }
            decodeAudioIfReady();
            if (phase === "play" && audioBuffer && !audioSource) {
              startBufferPlayback(getPlayTimeSec(performance.now()));
              detachGestureListeners();
            }
          });
        } catch (_) {
          decodeFailed = true;
          audioCtx = null;
        }
        return audioCtx;
      }

      function playSilentUnlock() {
        if (!audioCtx) return;
        try {
          const buf = audioCtx.createBuffer(1, 1, 22050);
          const src = audioCtx.createBufferSource();
          src.buffer = buf;
          src.connect(audioCtx.destination);
          src.start(0);
        } catch (_) {}
      }

      function stopBufferPlayback() {
        if (!audioSource) return;
        try {
          audioSource.stop();
        } catch (_) {}
        try {
          audioSource.disconnect();
        } catch (_) {}
        audioSource = null;
      }

      function getPlayTimeSec(now) {
        if (
          audioSource &&
          audioCtx &&
          audioCtx.state === "running" &&
          audioSyncDur > 0 &&
          meta &&
          Math.abs(audioSyncDur - meta.duration) < 0.5
        ) {
          const elapsed = Math.max(0, audioCtx.currentTime - audioStartCtxTime);
          const t = (audioStartOffset + elapsed) % meta.duration;
          activeOffsetSec = t;
          phaseStartMs = now;
          return t;
        }
        if (
          fallbackAudio &&
          !fallbackAudio.paused &&
          !fallbackAudio.ended &&
          fallbackAudio.readyState >= 2 &&
          meta &&
          meta.duration > 0
        ) {
          const t = fallbackAudio.currentTime % meta.duration;
          activeOffsetSec = t;
          phaseStartMs = now;
          return t;
        }
        const elapsedSec = (now - phaseStartMs) / 1000;
        return (activeOffsetSec + elapsedSec) % meta.duration;
      }

      function startBufferPlayback(offsetSec) {
        if (!audioCtx || !audioBuffer || audioCtx.state !== "running" || !meta) return false;
        const bufDur = audioBuffer.duration;
        if (!bufDur || bufDur <= 0.05) return false;

        stopBufferPlayback();
        const src = audioCtx.createBufferSource();
        src.buffer = audioBuffer;
        src.loop = true;
        src.loopStart = 0;
        const syncDur =
          Math.abs(bufDur - meta.duration) < 0.5 ? Math.min(bufDur, meta.duration) : bufDur;
        src.loopEnd = syncDur;
        src.connect(audioCtx.destination);

        const safeOffset = ((offsetSec % syncDur) + syncDur) % syncDur;
        src.start(0, safeOffset);

        audioSource = src;
        audioStartCtxTime = audioCtx.currentTime;
        audioStartOffset = safeOffset;
        audioSyncDur = syncDur;
        return true;
      }

      function initFallbackAudio() {
        if (fallbackAudio || !meta || !meta.audioFile) return;
        fallbackAudio = new Audio(`/data/${VIDEO_ID}/${meta.audioFile}`);
        fallbackAudio.preload = "auto";
        fallbackAudio.loop = true;
        fallbackAudio.playsInline = true;
        fallbackAudio.load();
      }

      function startFallbackAudio(offsetSec) {
        if (!fallbackAudio || fallbackAudioStarted) return;
        fallbackAudio.muted = false;
        if (fallbackAudio.readyState >= 1 && meta && meta.duration > 0) {
          const clamped = ((offsetSec % meta.duration) + meta.duration) % meta.duration;
          try {
            fallbackAudio.currentTime = clamped;
          } catch (_) {}
        }
        const pr = fallbackAudio.play();
        if (pr && typeof pr.then === "function") {
          pr.then(() => {
            fallbackAudioStarted = true;
            detachGestureListeners();
          }).catch(() => {
            attachGestureListeners();
          });
        }
      }

      function decodeAudioIfReady() {
        if (!hasAudio || !audioRawBytes || audioBuffer || decodingAudio || decodeFailed) return;
        const ac = ensureAudioContext();
        if (!ac) {
          initFallbackAudio();
          return;
        }
        decodingAudio = true;
        const copy = audioRawBytes.slice(0);
        ac.decodeAudioData(
          copy,
          (decoded) => {
            decodingAudio = false;
            audioBuffer = decoded;
            audioRawBytes = null;
            if (phase === "play" && !audioSource && audioCtx && audioCtx.state === "running") {
              startBufferPlayback(getPlayTimeSec(performance.now()));
              detachGestureListeners();
            }
          },
          () => {
            decodingAudio = false;
            decodeFailed = true;
            audioRawBytes = null;
            initFallbackAudio();
            if (phase === "play") {
              startFallbackAudio(getPlayTimeSec(performance.now()));
            }
          }
        );
      }

      function tryStartAudioNow(offsetSec) {
        if (!hasAudio || audioFetchFailed) return;
        if (audioBuffer && audioCtx && audioCtx.state === "running") {
          if (startBufferPlayback(offsetSec)) {
            detachGestureListeners();
            return;
          }
        }
        if (decodeFailed) {
          initFallbackAudio();
          startFallbackAudio(offsetSec);
          return;
        }
        if (audioCtx && audioCtx.state !== "running") {
          attachGestureListeners();
        }
      }

      function onUserGesture() {
        if (!hasAudio || audioFetchFailed) {
          gateDismissed = true;
          hideTapCue();
          detachGestureListeners();
          maybeStartIntro();
          return;
        }

        const ac = ensureAudioContext();
        if (ac) {
          if (ac.state !== "running") {
            playSilentUnlock();
            ac.resume()
              .then(() => {
                if (ac.state === "running") {
                  decodeAudioIfReady();
                  if (phase === "play" && audioBuffer && !audioSource) {
                    startBufferPlayback(getPlayTimeSec(performance.now()));
                    detachGestureListeners();
                  }
                }
              })
              .catch(() => {});
          }
          decodeAudioIfReady();
        }

        if (!gateDismissed) {
          gateDismissed = true;
          hideTapCue();
          maybeStartIntro();
        }

        if (phase === "play") {
          if (audioSource && ac && ac.state === "running") {
            detachGestureListeners();
          } else if (audioBuffer && ac && ac.state === "running") {
            startBufferPlayback(getPlayTimeSec(performance.now()));
            detachGestureListeners();
          } else if (decodeFailed) {
            initFallbackAudio();
            startFallbackAudio(getPlayTimeSec(performance.now()));
          }
        }
      }

      function onKeyGesture(e) {
        if (e.key === "Escape") return;
        if ((e.ctrlKey || e.metaKey) && ["+", "-", "=", "0", "s", "S"].includes(e.key)) return;
        onUserGesture();
      }

      document.addEventListener("visibilitychange", () => {
        if (document.hidden || !hasAudio || phase !== "play") return;
        if (audioCtx && audioCtx.state !== "running") {
          audioCtx.resume().catch(() => {});
          attachGestureListeners();
        }
      });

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

      function maybeStartIntro() {
        if (phase !== "boot" || !framesReady) return;
        if (hasAudio && !gateDismissed && !audioFetchFailed) return;
        hideTapCue();
        resize();
        introFrameIdx = pickIntroFrame();
        particles = buildParticles(introFrameIdx);
        phase = "intro";
        phaseStartMs = performance.now();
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
            activeOffsetSec = introFrameIdx / meta.fps;
            tryStartAudioNow(activeOffsetSec);
          }
        } else if (phase === "play") {
          const t = getPlayTimeSec(now);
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

      async function prefetchAudio() {
        try {
          const res = await fetch(`/data/${VIDEO_ID}/${meta.audioFile}`);
          if (!res.ok) throw new Error(`audio HTTP ${res.status}`);
          audioRawBytes = await res.arrayBuffer();
          decodeAudioIfReady();
        } catch (err) {
          console.error(err);
          audioFetchFailed = true;
          gateDismissed = true;
          hideTapCue();
          detachGestureListeners();
          maybeStartIntro();
        }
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
          hasAudio = Boolean(meta.hasAudio && meta.audioFile);

          const tasks = [];

          if (hasAudio) {
            const ac = ensureAudioContext();
            if (ac && ac.state === "running") {
              gateDismissed = true;
            } else {
              attachGestureListeners();
              showTapCue();
            }
            tasks.push(prefetchAudio());
          } else {
            gateDismissed = true;
          }

          const frameTask = fetch(`/data/${VIDEO_ID}/frames.bin.gz`)
            .then((r) => {
              if (!r.ok) throw new Error("Failed to load frames");
              return r.arrayBuffer();
            })
            .then(decodeFrames)
            .then((bytes) => {
              frameBytes = bytes;
              framesReady = true;
              maybeStartIntro();
            });

          tasks.push(frameTask);
          await Promise.all(tasks);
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


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id == ADMIN_ID


def is_public_https(url: str) -> bool:
    return url.startswith("https://") and "localhost" not in url and "127.0.0.1" not in url


async def _read_index_from_channel(bot) -> tuple[dict[str, dict], int | None]:
    chat = await bot.get_chat(STORE_CHAT_ID)
    pinned = chat.pinned_message
    if not pinned or not pinned.document:
        return {}, None

    doc = pinned.document
    caption = (pinned.caption or "").strip()
    if caption != INDEX_CAPTION and doc.file_name != INDEX_FILENAME:
        return {}, None

    if doc.file_size and doc.file_size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("Pinned index file exceeds the 20 MiB download limit.")

    tg_file = await bot.get_file(doc.file_id)
    raw = await tg_file.download_as_bytearray()
    data = json.loads(bytes(raw).decode("utf-8"))
    if not isinstance(data, dict):
        return {}, pinned.message_id
    return data, pinned.message_id


async def _write_index_to_channel(bot, index_data: dict[str, dict]) -> None:
    global _INDEX_MSG_ID
    payload = json.dumps(index_data, separators=(",", ":")).encode("utf-8")
    if len(payload) > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("Index file exceeded the 20 MiB Telegram download limit.")

    if _INDEX_MSG_ID is not None:
        try:
            media = InputMediaDocument(
                media=io.BytesIO(payload),
                caption=INDEX_CAPTION,
                filename=INDEX_FILENAME,
            )
            await bot.edit_message_media(
                chat_id=STORE_CHAT_ID,
                message_id=_INDEX_MSG_ID,
                media=media,
            )
            return
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return
            print(f"Index edit failed ({exc}); sending a new pinned index.")

    sent = await bot.send_document(
        chat_id=STORE_CHAT_ID,
        document=io.BytesIO(payload),
        filename=INDEX_FILENAME,
        caption=INDEX_CAPTION,
        disable_notification=True,
    )
    _INDEX_MSG_ID = sent.message_id
    await bot.pin_chat_message(
        chat_id=STORE_CHAT_ID,
        message_id=sent.message_id,
        disable_notification=True,
    )


async def _ensure_index_loaded_locked(bot) -> None:
    global _INDEX_MSG_ID, _INDEX_LOADED
    if _INDEX_LOADED:
        return
    index_data, pinned_msg_id = await _read_index_from_channel(bot)
    _INDEX_MSG_ID = pinned_msg_id
    _STORE_INDEX.clear()
    _STORE_INDEX.update(index_data)
    _INDEX_LOADED = True


async def store_restore_all(bot) -> tuple[list[str], list[str]]:
    restored: list[str] = []
    skipped: list[str] = []

    async with STORE_LOCK:
        await _ensure_index_loaded_locked(bot)

        for video_id, entry in list(_STORE_INDEX.items()):
            if not ID_PATTERN.match(video_id) or not isinstance(entry, dict):
                continue
            file_id = entry.get("file_id")
            if not isinstance(file_id, str) or not file_id:
                skipped.append(video_id)
                continue

            target_dir = OUTPUT_DIR / video_id
            if (target_dir / "meta.json").exists() and (target_dir / "frames.bin.gz").exists():
                restored.append(video_id)
                continue

            tmp_dir = OUTPUT_DIR / f".tmp_{video_id}"
            try:
                tg_file = await bot.get_file(file_id)
                blob = bytes(await tg_file.download_as_bytearray())

                shutil.rmtree(tmp_dir, ignore_errors=True)
                tmp_dir.mkdir(parents=True, exist_ok=True)
                with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
                    names = set(zf.namelist())
                    if not REQUIRED_FILES.issubset(names):
                        print(f"Skipping invalid archive for {video_id}")
                        skipped.append(video_id)
                        continue
                    for fname in ALLOWED_FILES:
                        if fname in names:
                            (tmp_dir / fname).write_bytes(zf.read(fname))

                shutil.rmtree(target_dir, ignore_errors=True)
                tmp_dir.rename(target_dir)
                restored.append(video_id)
            except Exception as exc:
                print(f"Failed to restore {video_id}: {exc}")
                skipped.append(video_id)
            finally:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    print(f"Restored {len(restored)} hosted animation(s) from {STORE_CHAT_ID}.")
    return restored, skipped


async def store_save(
    bot,
    video_id: str,
    output_dir: Path,
    title: str,
    mode: str,
    size_kb: float,
    created_at: str,
) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
        for fname in ALLOWED_FILES:
            fpath = output_dir / fname
            if fpath.exists():
                zf.write(fpath, arcname=fname)
    payload = buf.getvalue()

    if len(payload) > MAX_DOWNLOAD_BYTES:
        size_mb = len(payload) / (1024 * 1024)
        raise RuntimeError(
            f"Archive is {size_mb:.1f} MiB, over Telegram's 20 MiB bot download limit."
        )

    caption = f"{title} | {mode.upper()} | {video_id}"[:1024]
    sent = await bot.send_document(
        chat_id=STORE_CHAT_ID,
        document=io.BytesIO(payload),
        filename=f"{video_id}.zip",
        caption=caption,
        disable_notification=True,
    )
    if not sent.document:
        raise RuntimeError("Telegram did not return a document for the uploaded archive.")

    async with STORE_LOCK:
        try:
            await _ensure_index_loaded_locked(bot)
            _STORE_INDEX[video_id] = {
                "msg_id": sent.message_id,
                "file_id": sent.document.file_id,
                "title": title,
                "mode": mode,
                "sizeKB": size_kb,
                "createdAt": created_at,
            }
            await _write_index_to_channel(bot, _STORE_INDEX)
        except Exception:
            _STORE_INDEX.pop(video_id, None)
            try:
                await bot.delete_message(chat_id=STORE_CHAT_ID, message_id=sent.message_id)
            except TelegramError:
                pass
            raise


async def store_delete(bot, video_id: str) -> tuple[bool, str]:
    target_dir = OUTPUT_DIR / video_id
    existed_local = target_dir.exists()
    shutil.rmtree(target_dir, ignore_errors=True)

    async with STORE_LOCK:
        try:
            await _ensure_index_loaded_locked(bot)
        except Exception as exc:
            print(f"Could not load channel index before delete: {exc}")

        entry = _STORE_INDEX.pop(video_id, None)
        if entry is not None:
            await _write_index_to_channel(bot, _STORE_INDEX)
            ch_msg_id = entry.get("msg_id")
            if isinstance(ch_msg_id, int):
                try:
                    await bot.delete_message(chat_id=STORE_CHAT_ID, message_id=ch_msg_id)
                    return True, f"removed from hosting and {STORE_CHAT_ID}"
                except BadRequest as exc:
                    return True, (
                        f"removed from hosting and index (will not restore); "
                        f"could not delete channel post ({exc})"
                    )
                except TelegramError as exc:
                    return True, (
                        f"removed from hosting and index; channel delete error ({exc})"
                    )
            return True, "removed from hosting and index"

    return existed_local, "local only"


def list_local_items() -> list[dict]:
    items: list[dict] = []
    for entry in OUTPUT_DIR.iterdir():
        if not entry.is_dir() or not ID_PATTERN.match(entry.name):
            continue
        meta_path = entry / "meta.json"
        if not meta_path.exists():
            continue
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            meta = {}
        items.append(
            {
                "id": entry.name,
                "title": str(meta.get("title") or entry.name),
                "mode": "B&W" if meta.get("mode") == "bw" else "Color",
                "hasAudio": bool(meta.get("hasAudio")),
                "sizeKB": meta.get("sizeKB", 0),
                "createdAt": str(meta.get("createdAt") or ""),
                "mtime": meta_path.stat().st_mtime,
            }
        )
    items.sort(key=lambda x: (x["createdAt"], x["mtime"]), reverse=True)
    return items


def _build_list_chunks(items: list[dict], heading: str) -> list[tuple[str, InlineKeyboardMarkup]]:
    chunks: list[tuple[str, InlineKeyboardMarkup]] = []
    public = is_public_https(BASE_URL)
    per_chunk = 8

    for start in range(0, len(items), per_chunk):
        batch = items[start : start + per_chunk]
        lines = [heading if start == 0 else f"{heading} (cont.)"]
        buttons: list[list[InlineKeyboardButton]] = []

        for idx, item in enumerate(batch, start=start + 1):
            vid = item["id"]
            watch_url = f"{BASE_URL}/watch/{vid}"
            audio_tag = ", Audio" if item.get("hasAudio") else ""
            lines.append(
                f"{idx}. {item['title']} ({item['mode']}{audio_tag}, {item['sizeKB']} KB)\n   {watch_url}"
            )

            row: list[InlineKeyboardButton] = []
            if public:
                row.append(InlineKeyboardButton(f"Open #{idx}", url=watch_url))
            row.append(InlineKeyboardButton(f"Delete #{idx}", callback_data=f"del:{vid}"))
            buttons.append(row)

        chunks.append(("\n".join(lines), InlineKeyboardMarkup(buttons)))

    return chunks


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


async def send_hosted_list(bot, chat_id: int, heading: str) -> None:
    items = list_local_items()
    if not items:
        try:
            await bot.send_message(
                chat_id=chat_id, text=f"{heading}\nNo hosted animations yet."
            )
        except TelegramError as exc:
            print(f"Failed to send empty list: {exc}")
        return

    for text, markup in _build_list_chunks(items, heading):
        try:
            await bot.send_message(chat_id=chat_id, text=text, reply_markup=markup)
        except TelegramError as exc:
            print(f"Failed to send list chunk: {exc}")


async def on_startup(app) -> None:
    try:
        restored, skipped = await store_restore_all(app.bot)
    except Exception as exc:
        print(f"Restore error on startup: {exc}")
        try:
            await app.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"Bot is online, but failed to access {STORE_CHAT_ID}:\n{exc}\n\n"
                    f"Make sure the bot is an admin in {STORE_CHAT_ID} with "
                    f"Post, Edit, and Delete Messages permissions."
                ),
            )
        except TelegramError:
            pass
        return

    if restored:
        heading = (
            f"Bot restarted! Auto-restored {len(restored)} hosted animation(s) from {STORE_CHAT_ID}.\n"
            f"Active server: {BASE_URL}"
        )
        if skipped:
            heading += f"\nSkipped {len(skipped)} missing/invalid entry(s)."
        await send_hosted_list(app.bot, ADMIN_ID, heading)
    else:
        note = f" (skipped {len(skipped)} missing/invalid entry(s))" if skipped else ""
        try:
            await app.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    f"Bot is online and connected to {STORE_CHAT_ID}.{note}\n"
                    f"Server: {BASE_URL}\n"
                    f"No previously hosted animations found."
                ),
            )
        except TelegramError as exc:
            print(f"Startup notification skipped: {exc}")


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("This bot is restricted to the owner.")
        return
    await update.message.reply_text(
        f"Send me any video (under 20 MB).\n"
        f"It will be stored in {STORE_CHAT_ID} with audio and auto-restored on every restart until you delete it.\n\n"
        "Commands:\n"
        "/list - View all hosted animations and live links\n"
        "/delete <id> - Remove an animation from hosting and the channel"
    )


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("This bot is restricted to the owner.")
        return
    await send_hosted_list(context.bot, update.message.chat_id, "Hosted ASCII Animations:")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await update.message.reply_text("This bot is restricted to the owner.")
        return
    if not context.args:
        await update.message.reply_text("Usage: /delete <video_id>\nCheck IDs with /list.")
        return

    video_id = context.args[0].strip().lower()
    if not ID_PATTERN.match(video_id):
        await update.message.reply_text("Invalid video ID.")
        return

    try:
        removed, detail = await store_delete(context.bot, video_id)
    except Exception as exc:
        await update.message.reply_text(f"Delete failed: {exc}")
        return

    if removed:
        await update.message.reply_text(f"Deleted {video_id} ({detail}).")
    else:
        await update.message.reply_text(f"Animation {video_id} was not found.")


async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await message.reply_text("This bot is restricted to the owner.")
        return

    media = message.video or message.document
    if media is None:
        return

    if media.file_size and media.file_size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            "Telegram Bot API only allows downloading files up to 20 MiB. "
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

    raw_title = (message.caption or getattr(media, "file_name", None) or "").strip()
    if raw_title:
        raw_title = re.sub(r"\s+", " ", raw_title.splitlines()[0].strip())
        if len(raw_title) > 40:
            raw_title = raw_title[:37] + "..."

    PENDING_JOBS[job_id] = {
        "path": str(input_path),
        "user_id": str(update.effective_user.id),
        "title": raw_title,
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

    if not is_admin(query.from_user.id):
        await safe_answer(query, "This bot is restricted to the owner.", show_alert=True)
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

    PENDING_JOBS.pop(job_id, None)
    input_path = job["path"]
    video_id = uuid.uuid4().hex[:10]
    output_dir = OUTPUT_DIR / video_id
    title = job.get("title") or f"{mode.upper()} {video_id}"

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
        meta["videoId"] = video_id
        meta["title"] = title
        meta["createdAt"] = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        (output_dir / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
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
    try:
        await store_save(
            context.bot,
            video_id,
            output_dir,
            title,
            mode,
            meta["sizeKB"],
            meta["createdAt"],
        )
        backup_note = f"Saved to {STORE_CHAT_ID} (auto-restores on restart)."
    except Exception as exc:
        backup_note = (
            f"Warning: channel backup to {STORE_CHAT_ID} failed ({exc}). "
            "Hosted locally for this run only."
        )

    audio_note = "with audio" if meta.get("hasAudio") else "no audio"
    print(
        f"Converted {video_id} ({label}, {audio_note}): {meta['cols']}x{meta['rows']}, "
        f"{meta['frameCount']} frames, {meta['sizeKB']} KB in {elapsed:.2f}s"
    )

    watch_url = f"{BASE_URL}/watch/{video_id}"
    msg = (
        f"Ready ({label}, {audio_note}) - {title}\n"
        f"ID: {video_id}\n"
        f"{watch_url}\n"
        f"{backup_note}"
    )

    row: list[InlineKeyboardButton] = []
    if is_public_https(BASE_URL):
        row.append(InlineKeyboardButton("Open ASCII", url=watch_url))
    row.append(InlineKeyboardButton("Delete", callback_data=f"del:{video_id}"))

    await safe_edit(
        query.message,
        msg,
        reply_markup=InlineKeyboardMarkup([row]),
        fallback_chat_id=chat_id,
        bot=context.bot,
    )


async def handle_delete_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return

    if not is_admin(query.from_user.id):
        await safe_answer(
            query, "Only the owner can delete hosted animations.", show_alert=True
        )
        return

    action, video_id = query.data.split(":", 1)
    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else query.from_user.id

    if action == "del":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "Confirm Delete", callback_data=f"delok:{video_id}"
                    ),
                    InlineKeyboardButton("Cancel", callback_data=f"delno:{video_id}"),
                ]
            ]
        )
        try:
            await context.bot.send_message(
                chat_id=chat_id,
                text=f"Permanently delete animation {video_id} from hosting and {STORE_CHAT_ID}?",
                reply_markup=kb,
            )
        except TelegramError as exc:
            print(f"Failed to send delete confirmation: {exc}")
        return

    if action == "delno":
        await safe_edit(query.message, f"Deletion cancelled for {video_id}.")
        return

    try:
        removed, detail = await store_delete(context.bot, video_id)
    except Exception as exc:
        await safe_edit(query.message, f"Delete failed for {video_id}: {exc}")
        return

    if removed:
        await safe_edit(query.message, f"Deleted {video_id} ({detail}).")
    else:
        await safe_edit(query.message, f"Animation {video_id} was already removed.")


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
        .read_timeout(60.0)
        .write_timeout(60.0)
        .media_write_timeout(60.0)
        .pool_timeout(10.0)
        .get_updates_connect_timeout(30.0)
        .get_updates_read_timeout(30.0)
        .get_updates_write_timeout(30.0)
        .get_updates_pool_timeout(10.0)
        .concurrent_updates(True)
        .post_init(on_startup)
        .build()
    )

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video)
    )
    app.add_handler(
        CallbackQueryHandler(handle_style_choice, pattern=r"^(bw|color):[a-f0-9]{8}$")
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_delete_action, pattern=r"^(del|delok|delno):[a-f0-9]{10}$"
        )
    )
    app.add_error_handler(error_handler)

    print(f"Bot running! Store: {STORE_CHAT_ID} | Web server: {BASE_URL} (port {PORT})")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()