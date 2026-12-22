import asyncio
import os
import re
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

from ascii_converter import convert_video_to_ascii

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

# Temporary pending jobs: {job_id: {"path": str, "user_id": str}}
PENDING_JOBS: dict[str, dict[str, str]] = {}

web_app = Flask(__name__)

WATCH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>ASCII Video Player</title>
  <style>
    body {
      margin: 0;
      min-height: 100vh;
      background: #000;
      color: #fff;
      font-family: "Courier New", monospace;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: center;
      gap: 16px;
      padding: 16px;
      box-sizing: border-box;
    }
    video {
      max-width: 100%;
      max-height: 78vh;
      border: 1px solid #333;
      background: #000;
    }
    a.btn {
      color: #000;
      background: #fff;
      padding: 10px 18px;
      text-decoration: none;
      font-weight: bold;
      border-radius: 4px;
    }
  </style>
</head>
<body>
  <video controls autoplay loop playsinline>
    <source src="/video/{{ video_id }}.mp4" type="video/mp4" />
    Your browser does not support video playback.
  </video>
  <a class="btn" href="/video/{{ video_id }}.mp4" download="ascii_{{ video_id }}.mp4">
    Download MP4
  </a>
</body>
</html>
"""


@web_app.get("/watch/<video_id>")
def watch_video(video_id: str):
    if not ID_PATTERN.match(video_id):
        abort(404)
    if not (OUTPUT_DIR / f"{video_id}.mp4").exists():
        abort(404)
    return render_template_string(WATCH_TEMPLATE, video_id=video_id)


@web_app.get("/video/<video_id>.mp4")
def serve_video(video_id: str):
    if not ID_PATTERN.match(video_id):
        abort(404)
    return send_from_directory(
        OUTPUT_DIR,
        f"{video_id}.mp4",
        mimetype="video/mp4",
        conditional=True,
    )


def run_web_server():
    web_app.run(host="0.0.0.0", port=PORT, use_reloader=False)


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Mujhe koi bhi video bhejo (20 MB se chhota).\n"
        "Main use B&W ya Colorful ASCII me convert karke ek open link de dunga!"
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
    output_path = OUTPUT_DIR / f"{video_id}.mp4"

    label = "B&W ASCII" if mode == "bw" else "Colorful ASCII"
    await query.edit_message_text(f"{label} me convert ho raha hai... thoda wait karo.")

    try:
        await asyncio.to_thread(convert_video_to_ascii, input_path, str(output_path), mode)
    except Exception as exc:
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

    if is_public_https:
        btn = InlineKeyboardMarkup(
            [[InlineKeyboardButton("Open ASCII Video", url=watch_url)]]
        )
        await query.edit_message_text(
            f"Ready ({label})!\nLink: {watch_url}",
            reply_markup=btn,
        )
    else:
        await query.edit_message_text(f"Ready ({label})!\nLink: {watch_url}")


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