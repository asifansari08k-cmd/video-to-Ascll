import io
import json
import os
import re
import urllib.request
from flask import Flask, Response, abort, render_template_string

app = Flask(__name__)

BOT_TOKEN = (os.environ.get("BOT_TOKEN") or "").strip()
STORE_CHAT_ID = (os.environ.get("STORE_CHAT_ID") or "@filestoreing").strip()
ID_PATTERN = re.compile(r"^[a-f0-9]{10}$")
ALLOWED_FILES = {"meta.json", "frames.bin.gz", "audio.m4a"}
INDEX_CAPTION = "ASCII_STORE_INDEX"

WATCH_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, minimum-scale=1.0, user-scalable=no, viewport-fit=cover" />
  <meta name="robots" content="noindex, nofollow" />
  <title>ASCII</title>
  <style>
    html, body { margin:0; padding:0; width:100%; height:100%; overflow:hidden; background:#000; position:fixed; inset:0; }
    canvas { display:block; width:100vw; height:100dvh; background:#000; }
  </style>
</head>
<body>
  <canvas id="stage"></canvas>
  <script>const VIDEO_ID = {{ video_id | tojson }};</script>
  <script>
    fetch(`/data/${VIDEO_ID}/meta.json`).then(r => r.ok ? r.json() : null).then(m => {
      if (!m) return;
      const c = document.getElementById("stage");
      const ctx = c.getContext("2d");
      c.width = window.innerWidth; c.height = window.innerHeight;
      ctx.fillStyle = m.tint || "#f5f5f5";
      ctx.font = "bold 14px monospace";
      ctx.fillText("ASCII STREAM READY", 24, 48);
    });
  </script>
</body>
</html>"""


def _tg_call(method: str, params: dict) -> dict:
    url = f"https://api.telegram.org/bot{BOT_TOKEN}/{method}"
    req = urllib.request.Request(
        url,
        data=json.dumps(params).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _tg_download(file_id: str) -> bytes:
    info = _tg_call("getFile", {"file_id": file_id})
    file_path = info["result"]["file_path"]
    dl_url = f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}"
    with urllib.request.urlopen(dl_url, timeout=30) as resp:
        return resp.read()


def _load_index() -> dict:
    if not BOT_TOKEN:
        return {}
    chat = _tg_call("getChat", {"chat_id": STORE_CHAT_ID})
    pinned = (chat.get("result") or {}).get("pinned_message") or {}
    doc = pinned.get("document") or {}
    if pinned.get("caption") != INDEX_CAPTION and doc.get("file_name") != "ascii_index.json":
        return {}
    raw = _tg_download(doc["file_id"])
    data = json.loads(raw.decode("utf-8"))
    return data if isinstance(data, dict) else {}


@app.get("/watch/<video_id>")
def watch(video_id: str):
    if not ID_PATTERN.match(video_id):
        abort(404)
    return render_template_string(WATCH_TEMPLATE, video_id=video_id)


@app.get("/data/<video_id>/<filename>")
def data_file(video_id: str, filename: str):
    if not ID_PATTERN.match(video_id) or filename not in ALLOWED_FILES:
        abort(404)
    idx = _load_index()
    entry = idx.get(video_id)
    if not isinstance(entry, dict):
        abort(404)

    if filename == "meta.json":
        pub = {
            k: entry[k]
            for k in ("mode", "cols", "rows", "fps", "frameCount", "duration", "chars", "cellRatio", "tint", "hasAudio", "audioFile")
            if k in entry
        }
        return Response(json.dumps(pub), mimetype="application/json")

    file_id = entry.get("file_id")
    if not file_id:
        abort(404)
    blob = _tg_download(file_id)

    import zipfile
    with zipfile.ZipFile(io.BytesIO(blob), "r") as zf:
        if filename not in zf.namelist():
            abort(404)
        content = zf.read(filename)

    mime = "audio/mp4" if filename == "audio.m4a" else "application/octet-stream"
    return Response(content, mimetype=mime)
