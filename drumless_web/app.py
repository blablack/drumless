"""Upload a song, get it back without the drums. Run: uvicorn drumless_web.app:app"""
from __future__ import annotations

import json
import logging
import re
import subprocess
import tempfile
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, Response
from starlette.background import BackgroundTask

from . import worker
from .page import PAGE

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

MAX_BYTES = 500 * 1024 * 1024
ID = re.compile(r"^[0-9a-f]{12}$")
LABELS = {"original": "", "no_drums": " (no drums)", "drums": " (drums)"}
w = worker.Worker()


@asynccontextmanager
async def lifespan(_: FastAPI):
    w.start()
    yield


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


def known(track_id: str) -> dict:
    meta = ID.match(track_id) and worker.read_meta(track_id)
    if not meta:
        raise HTTPException(404)
    return meta


VENDOR = Path(__file__).parent / "vendor"


@app.get("/vendor/{name}")
def vendor(name: str) -> FileResponse:
    """The bundled browser libraries (see vendor/README.md)."""
    if name != "SignalsmithStretch.js":
        raise HTTPException(404)
    return FileResponse(VENDOR / name, media_type="text/javascript")


STATIC = Path(__file__).parent / "static"
ICONS = ("icon-192.png", "icon-512.png")
# Lets a phone install the page as an app (home screen / app list icon, opens without the browser's bars).
MANIFEST = {
    "name": "Drumless",
    "short_name": "Drumless",
    "description": "Songs without the drums, to practise along to.",
    "start_url": "/",
    "scope": "/",
    "display": "standalone",
    "background_color": "#14213d",
    "theme_color": "#3367d6",
    "icons": [
        {"src": f"/{name}", "sizes": f"{size}x{size}", "type": "image/png", "purpose": "any maskable"}
        for name, size in zip(ICONS, (192, 512))
    ],
}


@app.get("/manifest.webmanifest")
def manifest() -> Response:
    return Response(json.dumps(MANIFEST), media_type="application/manifest+json")


@app.get("/{name}.png")
def icon(name: str) -> FileResponse:
    if f"{name}.png" not in ICONS:
        raise HTTPException(404)
    return FileResponse(STATIC / f"{name}.png", media_type="image/png")


@app.get("/health")
def health() -> dict:
    return {"ok": True}


@app.get("/", response_class=HTMLResponse)
def index() -> str:
    return PAGE


@app.get("/song/{track_id}", response_class=HTMLResponse)
def song_page(track_id: str) -> str:
    """The same page: it shows the player for this song when the address says so."""
    if not ID.match(track_id):
        raise HTTPException(404)
    return PAGE


@app.get("/api/tracks")
def tracks() -> dict:
    items = worker.list_tracks()
    queued = [m["id"] for m in reversed(items) if m["status"] == "queued"]
    for m in items:
        m["position"] = queued.index(m["id"]) + 1 if m["id"] in queued else None
    return {"tracks": items, "model": worker.MODEL}


@app.get("/api/log")
def current_log() -> dict:
    """Live log of the track being processed right now (empty when idle)."""
    track_id = w.current
    meta = track_id and worker.read_meta(track_id)
    if not meta:
        return {"id": None, "name": None, "lines": []}
    return {"id": track_id, "name": meta["name"], "lines": worker.tail_log(track_id)}


@app.post("/api/upload")
async def upload(file: UploadFile) -> dict:
    ext = Path(file.filename or "").suffix.lower()
    if ext not in worker.EXTENSIONS:
        raise HTTPException(415, f"unsupported file type {ext or '(none)'}")
    track_id, dest = worker.create_track(file.filename or "track", ext)
    size = 0
    try:
        with dest.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > MAX_BYTES:
                    raise HTTPException(413, "file too large (max 500 MB)")
                out.write(chunk)
    except BaseException:
        worker.delete_track(track_id)
        raise
    worker.write_meta(track_id, {
        "id": track_id, "name": Path(file.filename).stem, "original": dest.name,
        "size": size, "status": "queued", "created": time.time(), "error": None,
    })
    w.submit(track_id)
    return {"id": track_id}


@app.get("/files/{track_id}/{kind}")
def download(track_id: str, kind: str, dl: bool = False) -> FileResponse:
    meta = known(track_id)
    path = worker.file_for(track_id, kind)
    if not path:
        raise HTTPException(404)
    # No filename means inline playback; with one the browser saves it.
    return FileResponse(path, filename=f"{meta['name']}{LABELS[kind]}{path.suffix}" if dl else None)


@app.get("/files/{track_id}/{kind}/section")
def export_section(track_id: str, kind: str, a: float, b: float, name: str = "Loop") -> FileResponse:
    """Download seconds a..b of one output (a practice loop) as FLAC, at its original speed."""
    meta = known(track_id)
    path = worker.file_for(track_id, kind)
    if not path:
        raise HTTPException(404)
    if not 0 <= a < b < 86400:
        raise HTTPException(422, "need 0 <= a < b")
    with tempfile.NamedTemporaryFile(suffix=".flac", delete=False) as tmp:
        out = Path(tmp.name)
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{a:.3f}", "-i", str(path), "-t", f"{b - a:.3f}",
                        "-vn", "-c:a", "flac", str(out)], capture_output=True, check=True)
    except Exception:
        out.unlink(missing_ok=True)
        logging.getLogger("drumless").exception("export failed for %s/%s", track_id, kind)
        raise HTTPException(500, "could not export the section")
    section = re.sub(r"[/\\\x00-\x1f]", "-", name).strip()[:60] or "Loop"
    return FileResponse(out, filename=f"{meta['name']}{LABELS[kind]} - {section}.flac",
                        background=BackgroundTask(out.unlink, missing_ok=True))


@app.get("/api/tracks/{track_id}/peaks/{kind}")
def peaks(track_id: str, kind: str) -> Response:
    """The waveform of one output: one byte per 1/200 s (see worker.compute_peaks)."""
    known(track_id)
    path = worker.file_for(track_id, kind)
    if not path:
        raise HTTPException(404)
    try:
        data = worker.peaks_for(track_id, kind, path)
    except Exception:
        logging.getLogger("drumless").exception("peaks failed for %s/%s", track_id, kind)
        raise HTTPException(500, "could not read the audio")
    return Response(data, media_type="application/octet-stream", headers={"Cache-Control": "private, max-age=3600"})


@app.post("/api/tracks/{track_id}/cancel")
def cancel(track_id: str) -> dict:
    meta = known(track_id)
    if meta["status"] not in ("separating", "mixing"):
        raise HTTPException(409, "not processing")
    worker.cancel(track_id)
    return {"ok": True}


@app.post("/api/tracks/{track_id}/rename")
def rename(track_id: str, body: dict) -> dict:
    meta = known(track_id)
    # The worker rewrites its own copy of meta.json while processing, which would undo a rename.
    if meta["status"] in ("separating", "mixing"):
        raise HTTPException(409, "still processing")
    name = str(body.get("name", "")).strip()[:200]
    if not name or any(c in name for c in "/\\\0"):
        raise HTTPException(422, "invalid name")
    worker.update_meta(track_id, name=name)
    return {"ok": True}


@app.post("/api/tracks/{track_id}/loops")
def set_loops(track_id: str, body: dict) -> dict:
    """Remember the practice loops of a track: a list of named sections (seconds a..b), which one is selected, and
    whether looping is switched on. The page sends the whole list each time."""
    meta = known(track_id)
    if meta["status"] in ("separating", "mixing"):
        raise HTTPException(409, "still processing")
    raw = body.get("loops")
    if not isinstance(raw, list) or len(raw) > 50:
        raise HTTPException(422, "need a list of at most 50 loops")
    items, seen = [], set()
    for x in raw:
        try:
            lid, name, a, b = str(x["id"]), str(x.get("name", "")).strip()[:60], float(x["a"]), float(x["b"])
        except (KeyError, TypeError, ValueError, AttributeError):
            raise HTTPException(422, "each loop needs id, a and b")
        if not 0 < len(lid) <= 20 or lid in seen or not 0 <= a < b < 86400:
            raise HTTPException(422, "bad or repeated id, or need 0 <= a < b")
        seen.add(lid)
        items.append({"id": lid, "name": name or "Loop", "a": round(a, 2), "b": round(b, 2)})
    sel = body.get("sel")
    sel = sel if sel in seen else None
    worker.update_meta(track_id, loops={"items": items, "sel": sel, "on": bool(body.get("on")) and sel is not None})
    return {"ok": True}


@app.post("/api/tracks/{track_id}/rate")
def set_rate(track_id: str, body: dict) -> dict:
    """Remember the playback speed of a track (1 = original)."""
    meta = known(track_id)
    if meta["status"] in ("separating", "mixing"):
        raise HTTPException(409, "still processing")
    try:
        rate = float(body["rate"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "need a numeric rate")
    if not 0.5 <= rate <= 1:
        raise HTTPException(422, "rate must be between 0.5 and 1")
    worker.update_meta(track_id, rate=rate)
    return {"ok": True}


@app.post("/api/tracks/{track_id}/click")
def set_click(track_id: str, body: dict) -> dict:
    """Remember the click for a track: first beat (ms), tempo (BPM), number of beats, whether it is switched on, and
    which three of start/end/BPM/beats the user sets (`mode`; the page works out the fourth), and `countin`: how many
    beats of click to play before the music when Play is pressed (0 = none)."""
    meta = known(track_id)
    if meta["status"] in ("separating", "mixing"):
        raise HTTPException(409, "still processing")
    try:
        start, bpm, beats, on = float(body["start"]), float(body["bpm"]), int(body["beats"]), bool(body.get("on", True))
    except (KeyError, TypeError, ValueError):
        raise HTTPException(422, "need numeric start, bpm and beats")
    try:
        countin = int(body.get("countin", 0))
    except (TypeError, ValueError):
        raise HTTPException(422, "countin must be a number of beats")
    mode = body.get("mode", "start")
    if mode not in ("start", "end", "span"):
        raise HTTPException(422, "mode must be start, end or span")
    if not (0 <= start < 86400000 and 20 <= bpm <= 400 and 0 <= beats <= 10000 and 0 <= countin <= 16):
        raise HTTPException(422, "start, bpm, beats or countin out of range")
    worker.update_meta(
        track_id, click={"start": round(start), "bpm": round(bpm, 4), "beats": beats, "mode": mode, "on": on, "countin": countin}
    )
    return {"ok": True}


@app.delete("/api/tracks/{track_id}")
def delete(track_id: str) -> dict:
    meta = known(track_id)
    if meta["status"] in ("separating", "mixing"):
        raise HTTPException(409, "still processing")
    worker.delete_track(track_id)
    return {"ok": True}
