import asyncio
import html
import io
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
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
from telegram.constants import ParseMode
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


def _parse_user_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        token = part.strip()
        if token.isdigit():
            ids.add(int(token))
    return ids


BOT_TOKEN = (
    os.environ.get("BOT_TOKEN") or "8705372194:AAFAjU7P7GOwJvgvIF16xeuFr1OBTLOC3qY"
).strip()
ADMIN_ID = int((os.environ.get("ADMIN_ID") or "8558656037").strip())
STORE_CHAT_ID = _parse_chat_id(os.environ.get("STORE_CHAT_ID") or "@filestoreing")
BASE_URL = os.environ.get("BASE_URL", "http://localhost:8000").rstrip("/")
PORT = int(os.environ.get("PORT", "8000"))

# GitHub Actions self-control config (auto-populated inside GitHub Actions)
GITHUB_TOKEN = (os.environ.get("GITHUB_TOKEN") or "").strip()
GITHUB_REPO = (os.environ.get("GITHUB_REPOSITORY") or "").strip()
GITHUB_RUN_ID = (os.environ.get("GITHUB_RUN_ID") or "").strip()
GITHUB_REF_NAME = (os.environ.get("GITHUB_REF_NAME") or "main").strip()
WORKFLOW_FILE = (os.environ.get("BOT_WORKFLOW_FILE") or "main.yml").strip()
PAUSED_RELEASE_TAG = "bot-paused"
GITHUB_API_VERSION = "2026-03-10"
USER_AGENT = "ascii-studio-bot"

INDEX_FILENAME = "ascii_index.json"
INDEX_CAPTION = "ASCII_STORE_INDEX"
INDEX_META_KEY = "_meta"
BOT_START_TIME = time.monotonic()

UPLOAD_DIR = Path("uploads").resolve()
OUTPUT_DIR = Path("outputs").resolve()
UPLOAD_DIR.mkdir(exist_ok=True)
OUTPUT_DIR.mkdir(exist_ok=True)

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # Telegram Bot API getFile limit (20 MiB)
ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
REQUIRED_FILES = {"meta.json", "frames.bin.gz"}
ALLOWED_FILES = {"meta.json", "frames.bin.gz", "audio.m4a"}
PUBLIC_META_KEYS = (
    "mode",
    "cols",
    "rows",
    "fps",
    "frameCount",
    "duration",
    "chars",
    "cellRatio",
    "tint",
    "hasAudio",
    "audioFile",
)
ADMIN_META_FILE = "admin_meta.json"
ITEMS_PER_PAGE = 5

STYLE_PRESETS = {
    "color": ("Original Color", "color", None),
    "white": ("Classic White", "bw", "#f5f5f5"),
    "green": ("Matrix Green", "bw", "#00ff66"),
    "cyan": ("Cyber Cyan", "bw", "#00e5ff"),
    "amber": ("Amber CRT", "bw", "#ffb000"),
}

TINT_PRESETS = {
    "white": ("White", "#f5f5f5"),
    "green": ("Green", "#00ff66"),
    "cyan": ("Cyan", "#00e5ff"),
    "amber": ("Amber", "#ffb000"),
    "rose": ("Rose", "#ff4d6d"),
    "violet": ("Violet", "#b388ff"),
}
TINT_TO_LABEL = {hex_val.lower(): label for label, hex_val in TINT_PRESETS.values()}

PENDING_JOBS: dict[str, dict[str, str]] = {}
PENDING_RENAME: dict[int, str] = {}
STORE_LOCK = asyncio.Lock()
_STORE_INDEX: dict[str, dict] = {}
_ALLOWED_USERS: set[int] = _parse_user_ids(os.environ.get("ALLOWED_USER_IDS") or "")
_INDEX_MSG_ID: int | None = None
_INDEX_LOADED = False

web_app = Flask(__name__)


@web_app.after_request
def _harden_headers(resp):
    resp.headers["X-Robots-Tag"] = "noindex, nofollow, noarchive"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Content-Type-Options"] = "nosniff"
    return resp


@web_app.errorhandler(404)
def _handle_404(_err):
    return ("Not found", 404, {"Content-Type": "text/plain; charset=utf-8"})


@web_app.errorhandler(500)
def _handle_500(_err):
    return ("Unavailable", 500, {"Content-Type": "text/plain; charset=utf-8"})


WATCH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, minimum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <meta name="robots" content="noindex, nofollow" />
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
      let tintColor = "#f5f5f5";
      let frameBytes = null;
      let framesReady = false;
      let cellCount = 0;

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
      let phase = "boot";
      let phaseStartMs = 0;
      let activeOffsetSec = 0;
      let lastAmbientMs = performance.now();

      function showTapCue() {
        tapCue.style.color = tintColor;
        tapCue.classList.add("show");
      }

      function hideTapCue() {
        tapCue.classList.remove("show");
      }

      function resolveTint() {
        if (meta && meta.mode === "bw" && typeof meta.tint === "string" && /^#[0-9a-f]{6}$/i.test(meta.tint)) {
          return meta.tint;
        }
        return "#f5f5f5";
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
        actx.fillStyle = tintColor;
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
        tintColor = resolveTint();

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
        ctx.fillStyle = tintColor;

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
            ctx.fillStyle = tintColor;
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
          if (!res.ok) throw new Error("audio unavailable");
          audioRawBytes = await res.arrayBuffer();
          decodeAudioIfReady();
        } catch (_) {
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
          if (!metaRes.ok) throw new Error("metadata unavailable");
          meta = await metaRes.json();
          tintColor = resolveTint();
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
              if (!r.ok) throw new Error("stream unavailable");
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
        } catch (_) {}
      }

      boot();
    })();
  </script>
  {% endraw %}
</body>
</html>
"""


def _esc(val: object) -> str:
    return html.escape(str(val or ""), quote=True)


def is_admin(user_id: int | None) -> bool:
    return user_id is not None and user_id == ADMIN_ID


def is_allowed_user(user_id: int | None) -> bool:
    if user_id is None:
        return False
    return user_id == ADMIN_ID or user_id in _ALLOWED_USERS


def is_public_https(url: str) -> bool:
    return url.startswith("https://") and "localhost" not in url and "127.0.0.1" not in url


def github_control_enabled() -> bool:
    return bool(GITHUB_TOKEN and GITHUB_REPO and "/" in GITHUB_REPO)


def _format_uptime() -> str:
    secs = int(max(0, time.monotonic() - BOT_START_TIME))
    days, rem = divmod(secs, 86400)
    hours, rem = divmod(rem, 3600)
    mins, sec = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h {mins}m"
    if hours > 0:
        return f"{hours}h {mins}m {sec}s"
    return f"{mins}m {sec}s"


def _format_size(kb: float) -> str:
    if kb >= 1024:
        return f"{kb / 1024.0:.2f} MB"
    return f"{kb:.1f} KB"


def _style_label(mode: str, tint: str | None) -> str:
    if mode != "bw":
        return "Original Color"
    t = (tint or "#f5f5f5").lower()
    return f"Mono ({TINT_TO_LABEL.get(t, t)})"


def _write_split_meta(output_dir: Path, public_meta: dict, admin_meta: dict) -> None:
    clean_pub = {k: public_meta[k] for k in PUBLIC_META_KEYS if k in public_meta}
    if clean_pub.get("mode") == "bw" and not clean_pub.get("tint"):
        clean_pub["tint"] = "#f5f5f5"
    (output_dir / "meta.json").write_text(json.dumps(clean_pub), encoding="utf-8")
    (output_dir / ADMIN_META_FILE).write_text(json.dumps(admin_meta), encoding="utf-8")


# ---------- GitHub Actions Self-Control Helpers ----------

def _gh_headers() -> dict[str, str]:
    return {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "X-GitHub-Api-Version": GITHUB_API_VERSION,
        "User-Agent": USER_AGENT,
        "Content-Type": "application/json",
    }


def _gh_request(
    method: str,
    path: str,
    payload: dict | None = None,
    timeout: int = 20,
) -> tuple[int, object]:
    url = f"https://api.github.com{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=_gh_headers(), method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            if not raw:
                return resp.status, None
            return resp.status, json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        return exc.code, raw


def gh_is_paused() -> bool | None:
    if not github_control_enabled():
        return None
    status, _ = _gh_request(
        "GET", f"/repos/{GITHUB_REPO}/releases/tags/{PAUSED_RELEASE_TAG}"
    )
    if status == 200:
        return True
    if status == 404:
        return False
    return None


def gh_set_paused() -> None:
    if not github_control_enabled():
        raise RuntimeError("GitHub Actions control is not configured in this environment.")
    status, data = _gh_request(
        "POST",
        f"/repos/{GITHUB_REPO}/releases",
        payload={
            "tag_name": PAUSED_RELEASE_TAG,
            "name": "Bot Paused",
            "body": "Created automatically when the owner stopped the action from Telegram.",
            "draft": False,
            "prerelease": True,
            "make_latest": "false",
        },
    )
    if status in (200, 201):
        return
    if status == 422:
        check_status, _ = _gh_request(
            "GET", f"/repos/{GITHUB_REPO}/releases/tags/{PAUSED_RELEASE_TAG}"
        )
        if check_status == 200:
            return
    raise RuntimeError(
        f"Failed to set pause flag (HTTP {status}: {str(data)[:180]}). "
        "Make sure workflow permissions include contents: write."
    )


def gh_clear_paused() -> None:
    if not github_control_enabled():
        return
    status, data = _gh_request(
        "GET", f"/repos/{GITHUB_REPO}/releases/tags/{PAUSED_RELEASE_TAG}"
    )
    if status == 200 and isinstance(data, dict) and "id" in data:
        _gh_request("DELETE", f"/repos/{GITHUB_REPO}/releases/{data['id']}")
    _gh_request("DELETE", f"/repos/{GITHUB_REPO}/git/refs/tags/{PAUSED_RELEASE_TAG}")


def gh_find_active_run_id() -> int | None:
    if GITHUB_RUN_ID.isdigit():
        return int(GITHUB_RUN_ID)
    if not github_control_enabled():
        return None
    status, data = _gh_request(
        "GET",
        f"/repos/{GITHUB_REPO}/actions/workflows/{urllib.parse.quote(WORKFLOW_FILE)}/runs?per_page=10",
    )
    if status != 200 or not isinstance(data, dict):
        return None
    for run in data.get("workflow_runs", []):
        if isinstance(run, dict) and run.get("status") != "completed":
            rid = run.get("id")
            if isinstance(rid, int):
                return rid
    return None


def gh_cancel_current_run() -> None:
    run_id = gh_find_active_run_id()
    if run_id is None:
        raise RuntimeError("Could not locate the active workflow run ID.")
    status, data = _gh_request(
        "POST", f"/repos/{GITHUB_REPO}/actions/runs/{run_id}/cancel"
    )
    if status not in (200, 202, 204):
        raise RuntimeError(
            f"Cancel request failed (HTTP {status}: {str(data)[:180]}). "
            "Ensure workflow permissions include actions: write."
        )


def gh_dispatch_restart() -> None:
    if not github_control_enabled():
        raise RuntimeError("GitHub Actions control is not configured in this environment.")
    gh_clear_paused()
    status, data = _gh_request(
        "POST",
        f"/repos/{GITHUB_REPO}/actions/workflows/{urllib.parse.quote(WORKFLOW_FILE)}/dispatches",
        payload={"ref": GITHUB_REF_NAME},
    )
    if status not in (200, 204):
        raise RuntimeError(
            f"Restart dispatch failed (HTTP {status}: {str(data)[:180]}). "
            "Ensure workflow permissions include actions: write."
        )


# ---------- Telegram Channel Storage Helpers ----------

def _serialize_index_payload() -> bytes:
    doc: dict[str, object] = dict(_STORE_INDEX)
    if _ALLOWED_USERS:
        doc[INDEX_META_KEY] = {"allowed_users": sorted(_ALLOWED_USERS)}
    return json.dumps(doc, separators=(",", ":")).encode("utf-8")


async def _read_index_from_channel(bot) -> tuple[dict[str, dict], set[int], int | None]:
    chat = await bot.get_chat(STORE_CHAT_ID)
    pinned = chat.pinned_message
    if not pinned or not pinned.document:
        return {}, set(), None

    doc = pinned.document
    caption = (pinned.caption or "").strip()
    if caption != INDEX_CAPTION and doc.file_name != INDEX_FILENAME:
        return {}, set(), None

    if doc.file_size and doc.file_size > MAX_DOWNLOAD_BYTES:
        raise RuntimeError("Pinned index file exceeds the 20 MiB download limit.")

    tg_file = await bot.get_file(doc.file_id)
    raw = await tg_file.download_as_bytearray()
    data = json.loads(bytes(raw).decode("utf-8"))
    if not isinstance(data, dict):
        return {}, set(), pinned.message_id

    allowed: set[int] = set()
    meta_block = data.pop(INDEX_META_KEY, None)
    if isinstance(meta_block, dict):
        raw_users = meta_block.get("allowed_users")
        if isinstance(raw_users, list):
            for u in raw_users:
                if isinstance(u, int):
                    allowed.add(u)
                elif isinstance(u, str) and u.isdigit():
                    allowed.add(int(u))

    entries = {k: v for k, v in data.items() if ID_PATTERN.match(k) and isinstance(v, dict)}
    return entries, allowed, pinned.message_id


async def _remove_index_from_channel_locked(bot) -> str:
    global _INDEX_MSG_ID
    if _INDEX_MSG_ID is None:
        return "already clean"

    msg_id = _INDEX_MSG_ID
    try:
        await bot.unpin_chat_message(chat_id=STORE_CHAT_ID, message_id=msg_id)
    except TelegramError:
        pass

    try:
        await bot.delete_message(chat_id=STORE_CHAT_ID, message_id=msg_id)
        _INDEX_MSG_ID = None
        return "removed empty index from channel"
    except BadRequest as exc:
        try:
            await bot.edit_message_media(
                chat_id=STORE_CHAT_ID,
                message_id=msg_id,
                media=InputMediaDocument(
                    media=io.BytesIO(b"{}"),
                    caption=INDEX_CAPTION,
                    filename=INDEX_FILENAME,
                ),
            )
        except TelegramError:
            pass
        return f"could not delete old index post ({exc}); emptied it instead"


async def _write_index_to_channel_locked(bot) -> str:
    global _INDEX_MSG_ID
    if not _STORE_INDEX and not _ALLOWED_USERS:
        return await _remove_index_from_channel_locked(bot)

    payload = _serialize_index_payload()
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
            return "updated"
        except BadRequest as exc:
            if "not modified" in str(exc).lower():
                return "unchanged"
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
    return "created"


async def _ensure_index_loaded_locked(bot) -> None:
    global _INDEX_MSG_ID, _INDEX_LOADED
    if _INDEX_LOADED:
        return
    entries, allowed, pinned_msg_id = await _read_index_from_channel(bot)
    _INDEX_MSG_ID = pinned_msg_id
    _STORE_INDEX.clear()
    _STORE_INDEX.update(entries)
    _ALLOWED_USERS.update(allowed)
    _INDEX_LOADED = True


async def store_set_user_access(bot, user_id: int, grant: bool) -> None:
    async with STORE_LOCK:
        await _ensure_index_loaded_locked(bot)
        if grant:
            _ALLOWED_USERS.add(user_id)
        else:
            _ALLOWED_USERS.discard(user_id)
        await _write_index_to_channel_locked(bot)


async def store_restore_all(bot) -> tuple[list[str], list[str]]:
    restored: list[str] = []
    skipped: list[str] = []

    async with STORE_LOCK:
        await _ensure_index_loaded_locked(bot)

        if not _STORE_INDEX and not _ALLOWED_USERS and _INDEX_MSG_ID is not None:
            await _remove_index_from_channel_locked(bot)

        for video_id, entry in list(_STORE_INDEX.items()):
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
                        skipped.append(video_id)
                        continue
                    for fname in ALLOWED_FILES:
                        if fname in names:
                            (tmp_dir / fname).write_bytes(zf.read(fname))

                raw_meta = json.loads((tmp_dir / "meta.json").read_text(encoding="utf-8"))
                mode = str(entry.get("mode") or raw_meta.get("mode") or "color")
                tint = entry.get("tint") or raw_meta.get("tint") or ("#f5f5f5" if mode == "bw" else None)
                if mode == "bw":
                    raw_meta["tint"] = tint
                owner_raw = entry.get("ownerId", ADMIN_ID)
                owner_id = int(owner_raw) if str(owner_raw).isdigit() else ADMIN_ID

                admin_meta = {
                    "videoId": video_id,
                    "ownerId": owner_id,
                    "title": str(entry.get("title") or raw_meta.get("title") or video_id),
                    "mode": mode,
                    "tint": tint,
                    "hasAudio": bool(entry.get("hasAudio", raw_meta.get("hasAudio", False))),
                    "sizeKB": float(entry.get("sizeKB", raw_meta.get("sizeKB", 0))),
                    "createdAt": str(entry.get("createdAt") or raw_meta.get("createdAt") or ""),
                }
                _write_split_meta(tmp_dir, raw_meta, admin_meta)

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


async def store_save(bot, video_id: str, output_dir: Path, admin_meta: dict) -> None:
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
            f"Archive is {size_mb:.1f} MiB, over Telegram's 20 MiB download limit."
        )

    title = admin_meta["title"]
    mode = admin_meta["mode"]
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
                "ownerId": int(admin_meta.get("ownerId", ADMIN_ID)),
                "title": title,
                "mode": mode,
                "tint": admin_meta.get("tint"),
                "hasAudio": bool(admin_meta.get("hasAudio")),
                "sizeKB": float(admin_meta.get("sizeKB", 0)),
                "createdAt": admin_meta["createdAt"],
            }
            await _write_index_to_channel_locked(bot)
        except Exception:
            _STORE_INDEX.pop(video_id, None)
            try:
                await bot.delete_message(chat_id=STORE_CHAT_ID, message_id=sent.message_id)
            except TelegramError:
                pass
            raise


async def store_update_fields(bot, video_id: str, **updates) -> bool:
    item_dir = OUTPUT_DIR / video_id
    if not item_dir.exists():
        return False

    pub_path = item_dir / "meta.json"
    adm_path = item_dir / ADMIN_META_FILE
    pub_meta = json.loads(pub_path.read_text(encoding="utf-8"))
    adm_meta = json.loads(adm_path.read_text(encoding="utf-8")) if adm_path.exists() else {}

    if "title" in updates:
        adm_meta["title"] = updates["title"]
    if "tint" in updates and pub_meta.get("mode") == "bw":
        pub_meta["tint"] = updates["tint"]
        adm_meta["tint"] = updates["tint"]

    _write_split_meta(item_dir, pub_meta, adm_meta)

    async with STORE_LOCK:
        await _ensure_index_loaded_locked(bot)
        if video_id in _STORE_INDEX:
            for k, v in updates.items():
                if k == "tint" and _STORE_INDEX[video_id].get("mode") != "bw":
                    continue
                _STORE_INDEX[video_id][k] = v
            await _write_index_to_channel_locked(bot)

    return True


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
            idx_status = await _write_index_to_channel_locked(bot)
            ch_msg_id = entry.get("msg_id")
            suffix = f" ({idx_status})" if (not _STORE_INDEX and not _ALLOWED_USERS) else ""
            if isinstance(ch_msg_id, int):
                try:
                    await bot.delete_message(chat_id=STORE_CHAT_ID, message_id=ch_msg_id)
                    return True, f"Deleted from hosting and store{suffix}."
                except BadRequest as exc:
                    return True, (
                        f"Removed from hosting & index{suffix}. "
                        f"Old channel post could not be deleted ({exc})."
                    )
                except TelegramError as exc:
                    return True, f"Removed from hosting & index{suffix}. Channel error: {exc}"
            return True, f"Removed from hosting & index{suffix}."

    return existed_local, "Removed local files only."


def load_local_item(video_id: str) -> dict | None:
    entry = OUTPUT_DIR / video_id
    pub_path = entry / "meta.json"
    if not ID_PATTERN.match(video_id) or not pub_path.exists():
        return None
    try:
        pub = json.loads(pub_path.read_text(encoding="utf-8"))
    except Exception:
        pub = {}
    adm_path = entry / ADMIN_META_FILE
    try:
        adm = json.loads(adm_path.read_text(encoding="utf-8")) if adm_path.exists() else {}
    except Exception:
        adm = {}

    mode = str(adm.get("mode") or pub.get("mode") or "color")
    tint = adm.get("tint") or pub.get("tint") or ("#f5f5f5" if mode == "bw" else None)
    owner_raw = adm.get("ownerId", ADMIN_ID)
    owner_id = int(owner_raw) if str(owner_raw).isdigit() else ADMIN_ID

    return {
        "id": video_id,
        "ownerId": owner_id,
        "title": str(adm.get("title") or video_id),
        "mode": mode,
        "tint": tint,
        "style": _style_label(mode, tint),
        "hasAudio": bool(adm.get("hasAudio", pub.get("hasAudio", False))),
        "sizeKB": float(adm.get("sizeKB", 0)),
        "duration": float(pub.get("duration", 0)),
        "cols": int(pub.get("cols", 0)),
        "rows": int(pub.get("rows", 0)),
        "createdAt": str(adm.get("createdAt") or ""),
        "mtime": pub_path.stat().st_mtime,
    }


def list_local_items(owner_filter: int | None = None) -> list[dict]:
    items: list[dict] = []
    for entry in OUTPUT_DIR.iterdir():
        if not entry.is_dir() or not ID_PATTERN.match(entry.name):
            continue
        item = load_local_item(entry.name)
        if not item:
            continue
        if owner_filter is not None and item["ownerId"] != owner_filter:
            continue
        items.append(item)
    items.sort(key=lambda x: (x["createdAt"], x["mtime"]), reverse=True)
    return items


# ---------- Rich Admin UI Builders (HTML) ----------

async def _build_dashboard() -> tuple[str, InlineKeyboardMarkup]:
    items = list_local_items()
    total_kb = sum(i["sizeKB"] for i in items)
    audio_count = sum(1 for i in items if i["hasAudio"])

    paused_state = await asyncio.to_thread(gh_is_paused)
    if paused_state is False:
        guard_text = "Armed (auto-restart ON)"
    elif paused_state is True:
        guard_text = "Paused by owner"
    elif github_control_enabled():
        guard_text = "Checking..."
    else:
        guard_text = "Not configured (local)"

    text = (
        "<b>ASCII Studio — Control Panel</b>\n"
        "<blockquote>"
        f"<b>Status:</b> <code>Online</code>\n"
        f"<b>Uptime:</b> <code>{_esc(_format_uptime())}</code>\n"
        f"<b>Hosted:</b> <code>{len(items)}</code> ({audio_count} with audio)\n"
        f"<b>Guests:</b> <code>{len(_ALLOWED_USERS)}</code> allowed\n"
        f"<b>Storage:</b> <code>{_esc(_format_size(total_kb))}</code>\n"
        f"<b>Auto-Restart:</b> <code>{_esc(guard_text)}</code>\n"
        f"<b>Store:</b> <code>{_esc(STORE_CHAT_ID)}</code>\n"
        f"<b>Server:</b> <code>{_esc(BASE_URL)}</code>"
        "</blockquote>\n"
        "Send any video (under 20 MiB) to host it permanently."
    )

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton(f"Library ({len(items)})", callback_data="panel:list"),
                InlineKeyboardButton("Refresh", callback_data="panel:home"),
            ],
            [
                InlineKeyboardButton("Clean Index", callback_data="panel:clean"),
                InlineKeyboardButton("Upload Tips", callback_data="panel:upload"),
            ],
            [
                InlineKeyboardButton("Restart Action", callback_data="act:restart"),
                InlineKeyboardButton("Stop Action", callback_data="act:stop"),
            ],
        ]
    )
    return text, kb


def _build_library_page(page: int = 0, owner_filter: int | None = None) -> tuple[str, InlineKeyboardMarkup]:
    items = list_local_items(owner_filter=owner_filter)
    is_owner_view = owner_filter is None
    heading = "Hosted Library" if is_owner_view else "Your Animations"

    if not items:
        body = (
            "No animations hosted yet.\nSend me a video (under 20 MiB) to get a live ASCII link."
            if is_owner_view
            else "You have not created any animations yet.\nSend me a video (under 20 MiB) to start."
        )
        text = f"<b>{heading}</b>\n<blockquote>{body}</blockquote>"
        kb = (
            InlineKeyboardMarkup([[InlineKeyboardButton("Back to Panel", callback_data="panel:home")]])
            if is_owner_view
            else InlineKeyboardMarkup([])
        )
        return text, kb

    total_pages = max(1, (len(items) + ITEMS_PER_PAGE - 1) // ITEMS_PER_PAGE)
    page = max(0, min(page, total_pages - 1))
    start = page * ITEMS_PER_PAGE
    batch = items[start : start + ITEMS_PER_PAGE]
    public = is_public_https(BASE_URL)

    lines = [f"<b>{heading}</b> — <code>{len(items)}</code> total (page {page + 1}/{total_pages})"]
    buttons: list[list[InlineKeyboardButton]] = []

    for idx, item in enumerate(batch, start=start + 1):
        vid = item["id"]
        watch_url = f"{BASE_URL}/watch/{vid}"
        audio_tag = "Audio" if item["hasAudio"] else "Silent"
        if is_owner_view:
            lines.append(
                f"<blockquote>"
                f"<b>#{idx} {_esc(item['title'])}</b>\n"
                f"Style: <code>{_esc(item['style'])}</code> · {audio_tag} · <code>{_esc(_format_size(item['sizeKB']))}</code>\n"
                f"Owner: <code>{item['ownerId']}</code> · ID: <code>{vid}</code>\n"
                f"{_esc(watch_url)}"
                f"</blockquote>"
            )
            row: list[InlineKeyboardButton] = []
            if public:
                row.append(InlineKeyboardButton(f"Open #{idx}", url=watch_url))
            row.append(InlineKeyboardButton(f"Manage #{idx}", callback_data=f"item:{vid}"))
            buttons.append(row)
        else:
            lines.append(
                f"<blockquote>"
                f"<b>#{idx} {_esc(item['title'])}</b>\n"
                f"Style: <code>{_esc(item['style'])}</code> · {audio_tag}\n"
                f"{_esc(watch_url)}"
                f"</blockquote>"
            )
            if public:
                buttons.append([InlineKeyboardButton(f"Open #{idx}", url=watch_url)])

    nav: list[InlineKeyboardButton] = []
    if page > 0:
        nav.append(InlineKeyboardButton("Prev", callback_data=f"page:{page - 1}"))
    if is_owner_view:
        nav.append(InlineKeyboardButton("Panel", callback_data="panel:home"))
    if page + 1 < total_pages:
        nav.append(InlineKeyboardButton("Next", callback_data=f"page:{page + 1}"))
    if nav:
        buttons.append(nav)

    return "\n".join(lines), InlineKeyboardMarkup(buttons)


def _build_item_card(item: dict) -> tuple[str, InlineKeyboardMarkup]:
    vid = item["id"]
    watch_url = f"{BASE_URL}/watch/{vid}"
    audio_tag = "Yes" if item["hasAudio"] else "No"
    text = (
        f"<b>{_esc(item['title'])}</b>\n"
        "<blockquote>"
        f"<b>ID:</b> <code>{vid}</code>\n"
        f"<b>Owner:</b> <code>{item['ownerId']}</code>\n"
        f"<b>Style:</b> <code>{_esc(item['style'])}</code>\n"
        f"<b>Audio:</b> <code>{audio_tag}</code>\n"
        f"<b>Grid:</b> <code>{item['cols']}x{item['rows']}</code> · <code>{item['duration']:.1f}s</code>\n"
        f"<b>Size:</b> <code>{_esc(_format_size(item['sizeKB']))}</code>\n"
        f"<b>Created:</b> <code>{_esc(item['createdAt'] or 'Unknown')}</code>\n"
        f"<b>Link:</b> {_esc(watch_url)}"
        "</blockquote>"
    )
    rows: list[list[InlineKeyboardButton]] = []
    if is_public_https(BASE_URL):
        rows.append([InlineKeyboardButton("Open Live ASCII", url=watch_url)])

    edit_row = [InlineKeyboardButton("Rename", callback_data=f"ren:{vid}")]
    if item["mode"] == "bw":
        edit_row.append(InlineKeyboardButton("Change Color", callback_data=f"tint:{vid}"))
    rows.append(edit_row)
    rows.append(
        [
            InlineKeyboardButton("Delete", callback_data=f"del:{vid}"),
            InlineKeyboardButton("Back to Library", callback_data="panel:list"),
        ]
    )
    return text, InlineKeyboardMarkup(rows)


def _build_style_picker(job_id: str, title: str) -> tuple[str, InlineKeyboardMarkup]:
    display_title = _esc(title or "Untitled Video")
    text = (
        "<b>Choose ASCII Style</b>\n"
        f"<blockquote><b>Clip:</b> {display_title}\n"
        "Original Color keeps the video's RGB palette. Mono styles let you switch colors anytime later.</blockquote>"
    )
    kb = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("Original Color ASCII", callback_data=f"st:color:{job_id}")],
            [
                InlineKeyboardButton("Classic White", callback_data=f"st:white:{job_id}"),
                InlineKeyboardButton("Matrix Green", callback_data=f"st:green:{job_id}"),
            ],
            [
                InlineKeyboardButton("Cyber Cyan", callback_data=f"st:cyan:{job_id}"),
                InlineKeyboardButton("Amber CRT", callback_data=f"st:amber:{job_id}"),
            ],
        ]
    )
    return text, kb


# ---------- Flask Routes ----------

@web_app.get("/watch/<video_id>")
def watch_video(video_id: str):
    if not ID_PATTERN.match(video_id):
        abort(404)
    if not (OUTPUT_DIR / video_id / "meta.json").exists():
        abort(404)
    html_body = render_template_string(WATCH_TEMPLATE, video_id=video_id)
    return (
        html_body,
        200,
        {
            "Content-Type": "text/html; charset=utf-8",
            "Cache-Control": "no-store",
        },
    )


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
        max_age = 60
    elif filename == "frames.bin.gz":
        mime = "application/octet-stream"
        conditional = False
        max_age = 86400
    else:
        mime = "audio/mp4"
        conditional = True
        max_age = 86400

    return send_from_directory(
        target_dir,
        filename,
        mimetype=mime,
        conditional=conditional,
        max_age=max_age,
    )


def run_web_server():
    web_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


# ---------- Safe Telegram Helpers ----------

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
    parse_mode: str = ParseMode.HTML,
) -> None:
    if message is not None:
        for attempt in range(3):
            try:
                await message.edit_text(
                    text,
                    reply_markup=reply_markup,
                    parse_mode=parse_mode,
                    disable_web_page_preview=True,
                )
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
                parse_mode=parse_mode,
                disable_web_page_preview=True,
            )
        except TelegramError as exc:
            print(f"Failed to send fallback message: {exc}")


async def _deny_user(update: Update) -> None:
    if update.callback_query:
        await safe_answer(update.callback_query, "Access denied.", show_alert=True)
    elif update.message:
        try:
            await update.message.reply_text("Access denied.")
        except TelegramError:
            pass


async def _cancel_run_delayed(delay_sec: float) -> None:
    await asyncio.sleep(delay_sec)
    try:
        await asyncio.to_thread(gh_cancel_current_run)
    except Exception as exc:
        print(f"Cancel API call failed ({exc}); stopping process.")
        os._exit(0)


# ---------- Startup ----------

async def on_startup(app) -> None:
    try:
        restored, skipped = await store_restore_all(app.bot)
    except Exception as exc:
        print(f"Restore error on startup: {exc}")
        try:
            await app.bot.send_message(
                chat_id=ADMIN_ID,
                text=(
                    "<b>Bot Online (Store Error)</b>\n"
                    f"<blockquote>Could not access <code>{_esc(STORE_CHAT_ID)}</code>:\n"
                    f"<code>{_esc(exc)}</code>\n\n"
                    "Confirm admin permissions: Post, Edit, and Delete Messages.</blockquote>"
                ),
                parse_mode=ParseMode.HTML,
            )
        except TelegramError:
            pass
        return

    dash_text, dash_kb = await _build_dashboard()
    header = (
        f"<b>Auto-Restored {len(restored)} Animation(s)</b>\n"
        if restored
        else "<b>ASCII Studio Ready</b>\n"
    )
    if skipped:
        header += f"<i>Skipped {len(skipped)} invalid/missing entry(s).</i>\n"

    try:
        await app.bot.send_message(
            chat_id=ADMIN_ID,
            text=header + dash_text,
            reply_markup=dash_kb,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )
    except TelegramError as exc:
        print(f"Startup notification skipped: {exc}")

    if restored:
        lib_text, lib_kb = _build_library_page(0)
        try:
            await app.bot.send_message(
                chat_id=ADMIN_ID,
                text=lib_text,
                reply_markup=lib_kb,
                parse_mode=ParseMode.HTML,
                disable_web_page_preview=True,
            )
        except TelegramError as exc:
            print(f"Restored library message skipped: {exc}")


# ---------- Commands ----------

async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    uid = update.effective_user.id
    if is_admin(uid):
        await panel_cmd(update, context)
        return
    if not is_allowed_user(uid):
        await _deny_user(update)
        return
    await update.message.reply_text(
        "<b>ASCII Studio</b>\n"
        "<blockquote>Send any video (under 20 MiB) to get a live ASCII link.\n"
        "Use /list to view only the animations you created.</blockquote>",
        parse_mode=ParseMode.HTML,
    )


async def panel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    text, kb = await _build_dashboard()
    await update.message.reply_text(
        text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def list_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_allowed_user(uid):
        await _deny_user(update)
        return
    owner_filter = None if is_admin(uid) else uid
    text, kb = _build_library_page(0, owner_filter=owner_filter)
    await update.message.reply_text(
        text, reply_markup=kb, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


async def allow_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    if not context.args or not context.args[0].strip().isdigit():
        await update.message.reply_text(
            "Usage: <code>/allow &lt;user_id&gt;</code>", parse_mode=ParseMode.HTML
        )
        return
    target_uid = int(context.args[0].strip())
    if target_uid == ADMIN_ID:
        await update.message.reply_text("Owner already has full access.")
        return
    try:
        await store_set_user_access(context.bot, target_uid, grant=True)
        await update.message.reply_text(
            f"Allowed <code>{target_uid}</code> to convert videos and get their own links.",
            parse_mode=ParseMode.HTML,
        )
    except Exception as exc:
        await update.message.reply_text(
            f"Failed to save allowlist: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML
        )


async def revoke_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    if not context.args or not context.args[0].strip().isdigit():
        await update.message.reply_text(
            "Usage: <code>/revoke &lt;user_id&gt;</code>", parse_mode=ParseMode.HTML
        )
        return
    target_uid = int(context.args[0].strip())
    try:
        await store_set_user_access(context.bot, target_uid, grant=False)
        await update.message.reply_text(
            f"Revoked access for <code>{target_uid}</code>.", parse_mode=ParseMode.HTML
        )
    except Exception as exc:
        await update.message.reply_text(
            f"Failed to update allowlist: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML
        )


async def users_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    if not _ALLOWED_USERS:
        await update.message.reply_text("No guest users allowed yet.")
        return
    lines = "\n".join(f"• <code>{uid}</code>" for uid in sorted(_ALLOWED_USERS))
    await update.message.reply_text(
        f"<b>Allowed Guests</b>\n<blockquote>{lines}</blockquote>", parse_mode=ParseMode.HTML
    )


async def stats_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    items = list_local_items()
    total_kb = sum(i["sizeKB"] for i in items)
    usage = shutil.disk_usage("/")
    free_gb = usage.free / (1024 ** 3)
    total_gb = usage.total / (1024 ** 3)
    paused = await asyncio.to_thread(gh_is_paused)
    guard = "Paused" if paused is True else ("Armed" if paused is False else "Local / Unknown")

    text = (
        "<b>System Status</b>\n"
        "<blockquote>"
        f"<b>Uptime:</b> <code>{_esc(_format_uptime())}</code>\n"
        f"<b>Hosted Clips:</b> <code>{len(items)}</code>\n"
        f"<b>Guests:</b> <code>{len(_ALLOWED_USERS)}</code>\n"
        f"<b>Hosted Size:</b> <code>{_esc(_format_size(total_kb))}</code>\n"
        f"<b>Disk Free:</b> <code>{free_gb:.1f} GB / {total_gb:.1f} GB</code>\n"
        f"<b>Auto-Restart:</b> <code>{guard}</code>\n"
        f"<b>Active Run:</b> <code>{_esc(GITHUB_RUN_ID or 'local')}</code>"
        "</blockquote>"
    )
    await update.message.reply_text(text, parse_mode=ParseMode.HTML)


async def rename_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    if len(context.args) < 2:
        await update.message.reply_text(
            "Usage: <code>/rename &lt;id&gt; &lt;new title&gt;</code>",
            parse_mode=ParseMode.HTML,
        )
        return
    video_id = context.args[0].strip().lower()
    if not ID_PATTERN.match(video_id):
        await update.message.reply_text("Invalid animation ID.")
        return
    new_title = re.sub(r"\s+", " ", " ".join(context.args[1:])).strip()[:40]
    ok = await store_update_fields(context.bot, video_id, title=new_title)
    if ok:
        await update.message.reply_text(
            f"Renamed <code>{video_id}</code> to <b>{_esc(new_title)}</b>.",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text("Animation not found.")


async def delete_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    if not context.args:
        await update.message.reply_text(
            "Usage: <code>/delete &lt;id&gt;</code>", parse_mode=ParseMode.HTML
        )
        return
    video_id = context.args[0].strip().lower()
    if not ID_PATTERN.match(video_id):
        await update.message.reply_text("Invalid animation ID.")
        return
    try:
        removed, detail = await store_delete(context.bot, video_id)
    except Exception as exc:
        await update.message.reply_text(
            f"Delete failed: <code>{_esc(exc)}</code>", parse_mode=ParseMode.HTML
        )
        return
    if removed:
        await update.message.reply_text(_esc(detail), parse_mode=ParseMode.HTML)
    else:
        await update.message.reply_text("Animation not found.")


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Confirm Stop", callback_data="act:stopok"),
                InlineKeyboardButton("Cancel", callback_data="act:stopno"),
            ]
        ]
    )
    await update.message.reply_text(
        "<b>Stop Action?</b>\n"
        "<blockquote>This stops the running GitHub Action and pauses auto-restart "
        "until you manually run <code>main.yml</code> again.</blockquote>",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


async def restart_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    if not is_admin(update.effective_user.id if update.effective_user else None):
        await _deny_user(update)
        return
    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Confirm Restart", callback_data="act:restartok"),
                InlineKeyboardButton("Cancel", callback_data="act:restartno"),
            ]
        ]
    )
    await update.message.reply_text(
        "<b>Restart Action?</b>\n"
        "<blockquote>Triggers a fresh runner and replaces this one. "
        "Your hosted animations will auto-restore with new live links.</blockquote>",
        reply_markup=kb,
        parse_mode=ParseMode.HTML,
    )


async def cancel_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    uid = update.effective_user.id if update.effective_user else None
    if not is_admin(uid):
        await _deny_user(update)
        return
    if PENDING_RENAME.pop(uid, None):
        await update.message.reply_text("Rename cancelled.")
    else:
        await update.message.reply_text("Nothing to cancel.")


# ---------- Media & Text Handlers ----------

async def handle_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_allowed_user(uid):
        await _deny_user(update)
        return

    media = message.video or message.document
    if media is None:
        return

    if media.file_size and media.file_size > MAX_DOWNLOAD_BYTES:
        await message.reply_text(
            "<b>File too large.</b> Telegram Bot API limits downloads to <code>20 MiB</code>.",
            parse_mode=ParseMode.HTML,
        )
        return

    status = None
    try:
        status = await message.reply_text(
            "<i>Downloading video...</i>", parse_mode=ParseMode.HTML
        )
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
            f"<b>Download failed</b>\n<code>{_esc(last_exc)}</code>",
            fallback_chat_id=message.chat_id,
            bot=context.bot,
        )
        return

    raw_title = (message.caption or getattr(media, "file_name", None) or "").strip()
    if raw_title:
        raw_title = re.sub(r"\s+", " ", raw_title.splitlines()[0].strip())[:40]

    PENDING_JOBS[job_id] = {
        "path": str(input_path),
        "user_id": str(uid),
        "title": raw_title,
    }

    text, kb = _build_style_picker(job_id, raw_title)
    await safe_edit(
        status,
        text,
        reply_markup=kb,
        fallback_chat_id=message.chat_id,
        bot=context.bot,
    )


async def handle_text_input(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    message = update.message
    if message is None or not message.text or not update.effective_user:
        return
    uid = update.effective_user.id
    if not is_admin(uid):
        return

    target_id = PENDING_RENAME.pop(uid, None)
    if not target_id:
        return

    new_title = re.sub(r"\s+", " ", message.text).strip()[:40]
    if not new_title:
        await message.reply_text("Empty title ignored.")
        return

    ok = await store_update_fields(context.bot, target_id, title=new_title)
    if not ok:
        await message.reply_text("Animation not found.")
        return

    item = load_local_item(target_id)
    if item:
        text, kb = _build_item_card(item)
        await message.reply_text(
            f"<i>Title updated.</i>\n{text}",
            reply_markup=kb,
            parse_mode=ParseMode.HTML,
            disable_web_page_preview=True,
        )


# ---------- Callback Handlers ----------

async def handle_style_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    uid = query.from_user.id
    if not is_allowed_user(uid):
        await _deny_user(update)
        return

    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else uid
    _, preset_key, job_id = query.data.split(":", 2)

    preset = STYLE_PRESETS.get(preset_key)
    job = PENDING_JOBS.get(job_id)
    if not job or not preset:
        await safe_edit(
            query.message,
            "This upload request has expired.",
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return

    if job.get("user_id") != str(uid) and not is_admin(uid):
        await safe_answer(query, "Access denied.", show_alert=True)
        return

    PENDING_JOBS.pop(job_id, None)
    preset_label, mode, tint = preset
    input_path = job["path"]
    video_id = uuid.uuid4().hex[:10]
    output_dir = OUTPUT_DIR / video_id
    title = job.get("title") or f"{preset_label} {video_id[:4]}"

    await safe_edit(
        query.message,
        f"<i>Rendering <b>{_esc(preset_label)}</b>... please wait.</i>",
        fallback_chat_id=chat_id,
        bot=context.bot,
    )

    t0 = time.perf_counter()
    try:
        raw_meta = await asyncio.to_thread(
            convert_video_to_ascii_web, input_path, str(output_dir), mode
        )
        if mode == "bw" and tint:
            raw_meta["tint"] = tint
        created_at = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        admin_meta = {
            "videoId": video_id,
            "ownerId": uid,
            "title": title,
            "mode": mode,
            "tint": tint if mode == "bw" else None,
            "hasAudio": bool(raw_meta.get("hasAudio")),
            "sizeKB": float(raw_meta.get("sizeKB", 0)),
            "createdAt": created_at,
        }
        _write_split_meta(output_dir, raw_meta, admin_meta)
    except Exception as exc:
        shutil.rmtree(output_dir, ignore_errors=True)
        await safe_edit(
            query.message,
            f"<b>Conversion error</b>\n<code>{_esc(exc)}</code>",
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return
    finally:
        if os.path.exists(input_path):
            os.remove(input_path)

    elapsed = time.perf_counter() - t0
    try:
        await store_save(context.bot, video_id, output_dir, admin_meta)
        backup_line = "Synced to store channel (auto-restores on restart)"
    except Exception as exc:
        backup_line = f"Local only — store sync failed: {_esc(exc)}"

    print(
        f"Converted {video_id} ({preset_label}) by {uid}: {raw_meta['cols']}x{raw_meta['rows']}, "
        f"{raw_meta['frameCount']} frames, {admin_meta['sizeKB']} KB in {elapsed:.2f}s"
    )

    watch_url = f"{BASE_URL}/watch/{video_id}"
    audio_note = "Yes" if admin_meta["hasAudio"] else "No"

    if is_admin(uid):
        msg = (
            f"<b>Ready — {_esc(title)}</b>\n"
            "<blockquote>"
            f"<b>Style:</b> <code>{_esc(preset_label)}</code>\n"
            f"<b>Audio:</b> <code>{audio_note}</code> · <b>Time:</b> <code>{elapsed:.1f}s</code>\n"
            f"<b>Size:</b> <code>{_esc(_format_size(admin_meta['sizeKB']))}</code> · <b>ID:</b> <code>{video_id}</code>\n"
            f"<b>Link:</b> {_esc(watch_url)}\n"
            f"<b>Backup:</b> {backup_line}"
            "</blockquote>"
        )
        rows: list[list[InlineKeyboardButton]] = []
        if is_public_https(BASE_URL):
            rows.append([InlineKeyboardButton("Open Live ASCII", url=watch_url)])
        rows.append(
            [
                InlineKeyboardButton("Manage", callback_data=f"item:{video_id}"),
                InlineKeyboardButton("Delete", callback_data=f"del:{video_id}"),
            ]
        )
        markup = InlineKeyboardMarkup(rows)
    else:
        msg = (
            f"<b>Ready — {_esc(title)}</b>\n"
            "<blockquote>"
            f"<b>Style:</b> <code>{_esc(preset_label)}</code>\n"
            f"<b>Audio:</b> <code>{audio_note}</code>\n"
            f"<b>Link:</b> {_esc(watch_url)}"
            "</blockquote>"
        )
        markup = (
            InlineKeyboardMarkup([[InlineKeyboardButton("Open Live ASCII", url=watch_url)]])
            if is_public_https(BASE_URL)
            else None
        )

    await safe_edit(
        query.message,
        msg,
        reply_markup=markup,
        fallback_chat_id=chat_id,
        bot=context.bot,
    )


async def handle_panel_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    uid = query.from_user.id
    if not is_allowed_user(uid):
        await _deny_user(update)
        return

    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else uid

    if query.data.startswith("page:"):
        page = int(query.data.split(":", 1)[1])
        owner_filter = None if is_admin(uid) else uid
        text, kb = _build_library_page(page, owner_filter=owner_filter)
        await safe_edit(query.message, text, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)
        return

    if not is_admin(uid):
        await safe_answer(query, "Access denied.", show_alert=True)
        return

    action = query.data.split(":", 1)[1]
    if action == "home":
        text, kb = await _build_dashboard()
        await safe_edit(query.message, text, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)
    elif action == "list":
        text, kb = _build_library_page(0)
        await safe_edit(query.message, text, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)
    elif action == "upload":
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Back to Panel", callback_data="panel:home")]])
        await safe_edit(
            query.message,
            "<b>Upload Tips</b>\n"
            "<blockquote>"
            "• Send any video under <code>20 MiB</code> (caption becomes the title).\n"
            "• Clips over <code>60s</code> are trimmed to the first 60s.\n"
            "• Pick <b>Original Color</b> for RGB or any mono preset to recolor later.\n"
            "• Audio plays right after the scatter-swirl intro finishes."
            "</blockquote>",
            reply_markup=kb,
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
    elif action == "clean":
        async with STORE_LOCK:
            try:
                await _ensure_index_loaded_locked(context.bot)
                if not _STORE_INDEX and not _ALLOWED_USERS:
                    res = await _remove_index_from_channel_locked(context.bot)
                    msg = f"<b>Index Cleanup</b>\n<blockquote>{_esc(res)}.</blockquote>"
                else:
                    msg = (
                        "<b>Index Cleanup</b>\n"
                        f"<blockquote>Store still holds <code>{len(_STORE_INDEX)}</code> active animation(s) "
                        f"and <code>{len(_ALLOWED_USERS)}</code> guest record(s).</blockquote>"
                    )
            except Exception as exc:
                msg = f"<b>Cleanup failed</b>\n<code>{_esc(exc)}</code>"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Back to Panel", callback_data="panel:home")]])
        await safe_edit(query.message, msg, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)


async def handle_item_manage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if not is_admin(query.from_user.id):
        await _deny_user(update)
        return

    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else query.from_user.id
    action, video_id = query.data.split(":", 1)
    item = load_local_item(video_id)
    if not item:
        await safe_edit(
            query.message,
            "Animation not found.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Library", callback_data="panel:list")]]),
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return

    if action == "item":
        text, kb = _build_item_card(item)
        await safe_edit(query.message, text, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)
    elif action == "ren":
        PENDING_RENAME[query.from_user.id] = video_id
        kb = InlineKeyboardMarkup([[InlineKeyboardButton("Cancel", callback_data=f"item:{video_id}")]])
        await safe_edit(
            query.message,
            f"<b>Rename {_esc(item['title'])}</b>\n"
            "<blockquote>Reply with the new title (max 40 chars), or send <code>/cancel</code>.</blockquote>",
            reply_markup=kb,
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
    elif action == "tint":
        if item["mode"] != "bw":
            await safe_answer(query, "Tint only applies to Mono animations.", show_alert=True)
            return
        rows = [
            [
                InlineKeyboardButton("White", callback_data=f"stint:white:{video_id}"),
                InlineKeyboardButton("Green", callback_data=f"stint:green:{video_id}"),
                InlineKeyboardButton("Cyan", callback_data=f"stint:cyan:{video_id}"),
            ],
            [
                InlineKeyboardButton("Amber", callback_data=f"stint:amber:{video_id}"),
                InlineKeyboardButton("Rose", callback_data=f"stint:rose:{video_id}"),
                InlineKeyboardButton("Violet", callback_data=f"stint:violet:{video_id}"),
            ],
            [InlineKeyboardButton("Back", callback_data=f"item:{video_id}")],
        ]
        await safe_edit(
            query.message,
            f"<b>Pick Color — {_esc(item['title'])}</b>\n"
            "<blockquote>Updates instantly without re-uploading.</blockquote>",
            reply_markup=InlineKeyboardMarkup(rows),
            fallback_chat_id=chat_id,
            bot=context.bot,
        )


async def handle_tint_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if not is_admin(query.from_user.id):
        await _deny_user(update)
        return

    _, tint_key, video_id = query.data.split(":", 2)
    tint_info = TINT_PRESETS.get(tint_key)
    if not tint_info:
        await safe_answer(query, "Invalid color.", show_alert=True)
        return

    label, hex_val = tint_info
    await safe_answer(query, f"Updated to {label}")
    await store_update_fields(context.bot, video_id, tint=hex_val)
    item = load_local_item(video_id)
    if item:
        text, kb = _build_item_card(item)
        await safe_edit(query.message, text, reply_markup=kb)


async def handle_delete_action(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if not is_admin(query.from_user.id):
        await _deny_user(update)
        return

    action, video_id = query.data.split(":", 1)
    await safe_answer(query)
    chat_id = query.message.chat_id if query.message else query.from_user.id

    if action == "del":
        item = load_local_item(video_id)
        name = item["title"] if item else video_id
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Confirm Delete", callback_data=f"delok:{video_id}"),
                    InlineKeyboardButton("Cancel", callback_data=f"delno:{video_id}"),
                ]
            ]
        )
        await safe_edit(
            query.message,
            f"<b>Delete {_esc(name)}?</b>\n"
            f"<blockquote>ID: <code>{video_id}</code>\nRemoves it from hosting and the store channel.</blockquote>",
            reply_markup=kb,
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return

    if action == "delno":
        item = load_local_item(video_id)
        if item:
            text, kb = _build_item_card(item)
            await safe_edit(query.message, text, reply_markup=kb, fallback_chat_id=chat_id, bot=context.bot)
        else:
            await safe_edit(query.message, "Deletion cancelled.")
        return

    try:
        removed, detail = await store_delete(context.bot, video_id)
    except Exception as exc:
        await safe_edit(
            query.message,
            f"<b>Delete failed</b>\n<code>{_esc(exc)}</code>",
            fallback_chat_id=chat_id,
            bot=context.bot,
        )
        return

    kb = InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("Library", callback_data="panel:list"),
                InlineKeyboardButton("Panel", callback_data="panel:home"),
            ]
        ]
    )
    msg = _esc(detail) if removed else "Animation was already removed."
    await safe_edit(query.message, f"<b>Done</b>\n<blockquote>{msg}</blockquote>", reply_markup=kb)


async def handle_action_control(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    if query is None or not query.data:
        return
    if not is_admin(query.from_user.id):
        await _deny_user(update)
        return

    await safe_answer(query)
    action = query.data.split(":", 1)[1]

    if action == "stop":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Confirm Stop", callback_data="act:stopok"),
                    InlineKeyboardButton("Cancel", callback_data="act:stopno"),
                ]
            ]
        )
        await safe_edit(
            query.message,
            "<b>Stop Running Action?</b>\n"
            "<blockquote>This stops the active workflow and sets a pause flag so "
            "<code>autocratic.yml</code> will not auto-restart it until you start "
            "<code>main.yml</code> again from GitHub Actions.</blockquote>",
            reply_markup=kb,
        )
        return

    if action in ("stopno", "restartno"):
        text, kb = await _build_dashboard()
        await safe_edit(query.message, text, reply_markup=kb)
        return

    if action == "stopok":
        if not github_control_enabled():
            await safe_edit(
                query.message,
                "<b>Stop Unavailable</b>\n<blockquote>GitHub Actions variables are missing in this environment.</blockquote>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Panel", callback_data="panel:home")]]),
            )
            return
        try:
            await asyncio.to_thread(gh_set_paused)
        except Exception as exc:
            await safe_edit(
                query.message,
                f"<b>Could Not Pause Auto-Restart</b>\n<blockquote><code>{_esc(exc)}</code></blockquote>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Panel", callback_data="panel:home")]]),
            )
            return

        await safe_edit(
            query.message,
            "<b>Action Stopping</b>\n"
            "<blockquote>Auto-restart is paused. Cancelling run "
            f"<code>{_esc(GITHUB_RUN_ID or 'current')}</code> now.\n"
            "Start <code>main.yml</code> in GitHub Actions anytime to resume.</blockquote>",
        )
        asyncio.create_task(_cancel_run_delayed(1.2))
        return

    if action == "restart":
        kb = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton("Confirm Restart", callback_data="act:restartok"),
                    InlineKeyboardButton("Cancel", callback_data="act:restartno"),
                ]
            ]
        )
        await safe_edit(
            query.message,
            "<b>Restart Running Action?</b>\n"
            "<blockquote>Triggers a fresh runner and replaces this one. "
            "Your hosted animations will auto-restore with new live links.</blockquote>",
            reply_markup=kb,
        )
        return

    if action == "restartok":
        try:
            await asyncio.to_thread(gh_dispatch_restart)
        except Exception as exc:
            await safe_edit(
                query.message,
                f"<b>Restart Failed</b>\n<blockquote><code>{_esc(exc)}</code></blockquote>",
                reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("Panel", callback_data="panel:home")]]),
            )
            return

        await safe_edit(
            query.message,
            "<b>Restart Dispatched</b>\n"
            "<blockquote>A fresh runner is starting now. You will receive a new Control Panel "
            "and updated live links once it boots.</blockquote>",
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
    app.add_handler(CommandHandler("panel", panel_cmd))
    app.add_handler(CommandHandler("list", list_cmd))
    app.add_handler(CommandHandler("allow", allow_cmd))
    app.add_handler(CommandHandler("revoke", revoke_cmd))
    app.add_handler(CommandHandler("users", users_cmd))
    app.add_handler(CommandHandler("stats", stats_cmd))
    app.add_handler(CommandHandler("rename", rename_cmd))
    app.add_handler(CommandHandler("delete", delete_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("restart", restart_cmd))
    app.add_handler(CommandHandler("cancel", cancel_cmd))

    app.add_handler(
        MessageHandler(filters.VIDEO | filters.Document.VIDEO, handle_video)
    )
    app.add_handler(
        MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text_input)
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_style_choice, pattern=r"^st:(color|white|green|cyan|amber):[a-f0-9]{8}$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(handle_panel_action, pattern=r"^(panel:(home|list|clean|upload)|page:\d+)$")
    )
    app.add_handler(
        CallbackQueryHandler(handle_item_manage, pattern=r"^(item|ren|tint):[a-f0-9]{10}$")
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_tint_choice, pattern=r"^stint:(white|green|cyan|amber|rose|violet):[a-f0-9]{10}$"
        )
    )
    app.add_handler(
        CallbackQueryHandler(handle_delete_action, pattern=r"^(del|delok|delno):[a-f0-9]{10}$")
    )
    app.add_handler(
        CallbackQueryHandler(
            handle_action_control, pattern=r"^act:(stop|stopok|stopno|restart|restartok|restartno)$"
        )
    )
    app.add_error_handler(error_handler)

    print(f"ASCII Studio running | Store: {STORE_CHAT_ID} | Web: {BASE_URL} (port {PORT})")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()