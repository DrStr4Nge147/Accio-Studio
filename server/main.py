"""Accio Studio server. One origin, one port (default 7862): REST + WebSocket API and the built frontend.

Login is required for the API (auth.py) except from a browser on this PC at localhost. The server listens on loopback unless `lan_access` is set in settings.json
or `--host 0.0.0.0` is passed (Run_Accio.bat option 4).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import re
import socket
import threading
import time
import webbrowser
import uuid
from contextlib import asynccontextmanager
from typing import Any

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

import engine
import outputs
import sysinfo
import thumbs
import tunnels
import updates
from auth import Auth
from authapi import GuardMiddleware, local_trusted, router as auth_router
from modeldownloads import ModelDownloads
from modeldownloadsapi import router as model_downloads_router
from modelpathsapi import router as model_paths_router
from uploads import INPUT_NAME, UPLOAD_KINDS, UPLOADS_DIR, local_copy, migrate_legacy_input, router as uploads_router
from userdata import router as userdata_router
from comfy import ComfyClient, ComfyError
from config import DATA_DIR, FRONTEND_DIST, ROOT, comfy_dir, comfy_url, load_manifest, load_settings, template_files
from history import History
from jobs import JobManager
from logtail import read_log
from schemas import CharSheetParams, JobRequest, XyPlotParams
from sheets import SheetManager
from xyplot import XyPlotManager

log = logging.getLogger("accio")
STATIC_DIR = ROOT / "server" / "static"

MANIFEST = load_manifest()
REQUIRED_MODELS: dict[str, list[str]] = {}
for _m in MANIFEST["models"]:
    if _m["required"]:
        REQUIRED_MODELS.setdefault(_m["folder"], []).append(_m["file"])
THUMBS_DIR = DATA_DIR / "thumbs"


def sniff_image(head: bytes) -> tuple[str, str] | None:
    """(extension, mime) from magic bytes. Extensions are never trusted."""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png", "image/png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg", "image/jpeg"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp", "image/webp"
    return None


def image_is_complete(data: bytes, ext: str) -> bool:
    """A cut-off upload still has valid magic bytes, then fails inside ComfyUI ("image file is truncated"). Check the tail
    instead: PNG ends with IEND, JPEG with the EOI marker (some writers pad after it), WebP's RIFF size matches the file."""
    if ext == "png":
        return data[-12:-8] == b"\x00\x00\x00\x00" and data[-8:-4] == b"IEND"
    if ext == "jpg":
        return b"\xff\xd9" in data[-64:]
    return int.from_bytes(data[4:8], "little") + 8 <= len(data)


def save_upload_copy(subfolder: str, name: str, data: bytes) -> None:
    """Only needed when the backend does not write into data/uploads itself (an external one). Best effort: a failed copy only
    means the preview falls back to the backend's own file."""
    try:
        if not INPUT_NAME.fullmatch(name):
            return
        folder = UPLOADS_DIR / subfolder
        folder.mkdir(parents=True, exist_ok=True)
        if not (folder / name).exists():
            (folder / name).write_bytes(data)
    except OSError:
        log.warning("could not keep a copy of an upload")


def png_has_alpha(head: bytes) -> bool:
    return len(head) > 25 and head[25] == 6  # IHDR colour type 6 = RGBA


async def auto_unload(app: FastAPI, minutes: float) -> None:
    """Free the backend's GPU memory once nothing has run for `minutes` (setting `auto_unload_minutes`, default off)."""
    freed_for = None  # the last-activity time we already freed after
    while True:
        await asyncio.sleep(30)
        try:
            if app.state.history.active():
                continue
            last = app.state.history.list(1)
            idle_since = (last[0]["finished_at"] or last[0]["created_at"]) if last else 0.0
            if idle_since != freed_for and time.time() - idle_since >= minutes * 60:
                await app.state.comfy.free()
                freed_for = idle_since
                log.info("auto-unload: freed backend memory after %.0f idle minutes", minutes)
        except ComfyError:
            continue


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = load_settings()
    DATA_DIR.mkdir(exist_ok=True)
    app.state.settings = settings
    app.state.comfy = ComfyClient(comfy_url(settings))
    app.state.history = History(DATA_DIR / "history.db")
    if not str(settings["external_comfy_url"]).strip():
        await asyncio.to_thread(migrate_legacy_input, comfy_dir(settings) / "ComfyUI" / "input")
    app.state.jobs = JobManager(app.state.comfy, app.state.history)
    out_dir = outputs.output_dir(comfy_dir(settings)) if outputs.can_delete(settings, comfy_dir(settings)) else None
    app.state.sheets = SheetManager(app.state.jobs, app.state.history, app.state.comfy, out_dir)
    app.state.xyplots = XyPlotManager(app.state.jobs, app.state.history, app.state.comfy, out_dir)
    app.state.auth = Auth(DATA_DIR / "sessions.json", settings["session_days"])
    app.state.cache = {}
    app.state.downloads = ModelDownloads(MANIFEST, on_finish=app.state.cache.clear)
    await app.state.jobs.start()
    await app.state.sheets.resume()
    await app.state.xyplots.resume()
    unload = float(settings["auto_unload_minutes"])
    unloader = asyncio.create_task(auto_unload(app, unload), name="auto-unload") if unload > 0 else None
    if app.state.auth.setup_code:
        print("\n  FIRST RUN: no password is set yet.")
        print("  Open Accio on this PC to set it. From another device, the setup code is:")
        print(f"      {app.state.auth.setup_code}\n", flush=True)
    yield
    if unloader:
        unloader.cancel()
    app.state.downloads.cancel()
    await app.state.sheets.stop()
    await app.state.xyplots.stop()
    await app.state.jobs.stop()
    await app.state.comfy.aclose()


app = FastAPI(title="Accio Studio", lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


class SkipImageGZip:
    """Gzip JSON/HTML/JS but never result images (already compressed)."""

    def __init__(self, inner):
        self.gzip = GZipMiddleware(inner, minimum_size=1024)
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and ("/image/" in scope["path"] or scope["path"].startswith("/api/input/")):
            await self.inner(scope, receive, send)
        else:
            await self.gzip(scope, receive, send)


app.add_middleware(SkipImageGZip)
app.add_middleware(GuardMiddleware)  # added last = outermost: nothing private runs before the session check
app.include_router(auth_router)
app.include_router(model_paths_router)
app.include_router(model_downloads_router)
app.include_router(uploads_router)
app.include_router(userdata_router)


# --------------------------------------------------------------------------- error mapping

@app.exception_handler(ComfyError)
async def comfy_error(_: Request, e: ComfyError):
    log.warning("ComfyError kind=%s detail=%s", e.kind, e.detail[:500])
    code = 503 if e.kind == "offline" else 502 if e.kind == "error" else 422
    return JSONResponse({"error": {"code": e.kind, "message": e.user_message}}, status_code=code)


@app.exception_handler(engine.BuildError)
async def build_error(_: Request, e: engine.BuildError):
    return JSONResponse({"error": {"code": "invalid", "message": str(e)}}, status_code=422)


@app.exception_handler(StarletteHTTPException)
async def http_error(_: Request, e: StarletteHTTPException):
    return JSONResponse({"error": {"code": "http", "message": str(e.detail)}}, status_code=e.status_code)


@app.exception_handler(Exception)
async def unhandled(_: Request, e: Exception):
    log.exception("unhandled error")
    return JSONResponse({"error": {"code": "internal", "message": "Something went wrong on the server."}}, status_code=500)


# --------------------------------------------------------------------------- helpers

async def cached(request: Request, key: str, ttl: float, fetch):
    cache = request.app.state.cache
    hit = cache.get(key)
    if hit and time.monotonic() - hit[0] < ttl:
        return hit[1]
    value = await fetch()
    cache[key] = (time.monotonic(), value)
    return value


async def make_catalog(request: Request, need_loras: bool = True, need_unets: bool = False) -> engine.Catalog:
    comfy: ComfyClient = request.app.state.comfy

    async def ksampler():
        return (await comfy.object_info("KSampler"))["KSampler"]["input"]["required"]

    async def variance():
        return (await comfy.object_info("RBG_Smart_Seed_Variance"))["RBG_Smart_Seed_Variance"]["input"]["required"]

    ks = await cached(request, "ksampler", 300, ksampler)
    var = await cached(request, "variance", 300, variance)
    loras = set(await comfy.models("loras")) if need_loras else None  # fresh each time (spec 6.6)
    unets = None
    if need_unets:
        unets = set(await comfy.models("diffusion_models"))
        try:
            unets |= set(await comfy.models("unet_gguf"))  # ComfyUI-GGUF lists .gguf files under its own folder name
        except ComfyError:
            pass  # pack not loaded: no GGUF models to offer
    return engine.Catalog(
        loras=loras, unets=unets, samplers=set(ks["sampler_name"][0]), schedulers=set(ks["scheduler"][0]), variance_spec=var
    )


def template_classes() -> set[str]:
    """Classes the app actually sends (output-only nodes are stripped before queueing, spec 4.4)."""
    return {
        n["class_type"]
        for p in template_files()
        for n in engine.strip_output_only(engine.load_template(p.stem)).values()
    }


# --------------------------------------------------------------------------- routes

@app.get("/api/health")
async def health(request: Request):
    comfy: ComfyClient = request.app.state.comfy
    try:
        stats = await comfy.system_stats()
    except ComfyError:
        return {
            "comfy_online": False,
            "missing_models": [],
            "missing_nodes": [],
            "warnings": [],
            "can_delete_files": outputs.can_delete(request.app.state.settings, comfy_dir(request.app.state.settings)),
        }
    missing = []
    for folder, names in REQUIRED_MODELS.items():
        have = set(await comfy.models(folder))
        missing += [f"{folder}/{n}" for n in names if engine.find_model(n, have) is None]
    info = await cached(request, "object_info_keys", 300, lambda: _object_info_keys(comfy))
    version = stats.get("system", {}).get("comfyui_version")
    pinned = MANIFEST["comfyui"]["version"]
    warnings = []
    if version and version != pinned:  # non-blocking (spec 11.3)
        warnings.append(
            f"The backend is version {version}, but the templates were exported against {pinned}. "
            "Outputs may differ; see scripts/export-templates.md to re-export."
        )
    return {
        "comfy_online": True,
        "comfy_version": version,
        "missing_models": missing,
        "missing_nodes": sorted(template_classes() - info),
        "warnings": warnings,
        "can_delete_files": outputs.can_delete(request.app.state.settings, comfy_dir(request.app.state.settings)),
    }


async def _object_info_keys(comfy: ComfyClient) -> set[str]:
    return set((await comfy.object_info()).keys())


@app.get("/api/catalog")
async def catalog(request: Request):
    cat = await make_catalog(request, need_unets=True)
    return {
        "loras": sorted(cat.loras or []),
        "edit_models": sorted(n for n in cat.unets or [] if "qwen" in n.lower() or engine.is_klein(n)),
        "samplers": sorted(cat.samplers or []),
        "schedulers": sorted(cat.schedulers or []),
        "variance": cat.variance_spec,
        "defaults": {**engine.create_defaults(), "edit": engine.edit_defaults()},
    }


@app.post("/api/build")
async def dry_run(req: JobRequest, request: Request):
    """Build the prompt without queueing it (inspection / structural comparison)."""
    if isinstance(req.params, XyPlotParams):
        raise HTTPException(422, "XY plots can only be queued.")
    cat = await make_catalog(
        request,
        need_loras=bool(getattr(req.params, "loras", None)),
        need_unets=bool(getattr(req.params, "unet_name", None)),
    )
    built = engine.build(req.params, cat, output_prefix=request.app.state.settings["output_prefix"])
    return {"template": built.template, "seeds": built.seeds, "warnings": built.warnings, "prompt": built.prompt}


@app.post("/api/jobs", status_code=201)
async def create_job(req: JobRequest, request: Request):
    prefix = request.app.state.settings["output_prefix"]
    if isinstance(req.params, XyPlotParams):
        # The X LoRAs live on the params, not in `loras`: the list is always needed (the generic check below would skip it).
        cat = await make_catalog(request, need_loras=True, need_unets=False)
        return await request.app.state.xyplots.create(req.params, cat, prefix)
    cat = await make_catalog(
        request,
        need_loras=bool(getattr(req.params, "loras", None)),
        need_unets=bool(getattr(req.params, "unet_name", None)),
    )
    if isinstance(req.params, CharSheetParams):
        return await request.app.state.sheets.create(req.params, cat, prefix)
    built = engine.build(req.params, cat, output_prefix=prefix)
    return await request.app.state.jobs.submit(built, req.params.model_dump(mode="json"))


@app.get("/api/jobs")
async def list_jobs(
    request: Request, limit: int = 30, before: float | None = None, status: str | None = None, group: str | None = None
):
    if status not in (None, "queued", "running", "done", "error", "cancelled") or group not in (None, "create", "edit"):
        raise HTTPException(422, "Unknown filter.")
    jobs = request.app.state.history.list(max(1, min(limit, 100)), before, status, group)
    return {"jobs": [request.app.state.jobs.public(j["id"]) for j in jobs]}


@app.get("/api/xyplots")
async def list_xyplots(request: Request, limit: int = 30):
    """XY plots, newest first. They are not part of /api/jobs (the gallery does not know this mode)."""
    jobs = request.app.state.history.list_mode("xyplot", max(1, min(limit, 100)))
    return {"jobs": [request.app.state.jobs.public(j["id"]) for j in jobs]}


@app.get("/api/jobs/{job_id}")
async def get_job(job_id: str, request: Request):
    job = request.app.state.jobs.public(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return job


@app.delete("/api/jobs/{job_id}")
async def delete_job(job_id: str, request: Request):
    """Delete a finished job: its history record, cached thumbnails and, for the bundled backend, its image files."""
    job = request.app.state.history.get(job_id)
    if not job or job["status"] in ("queued", "running"):
        raise HTTPException(404, "Job not found, or it is still running.")
    settings = request.app.state.settings
    files = {"deleted": 0, "failed": 0}
    if outputs.can_delete(settings, comfy_dir(settings)):
        files["deleted"], files["failed"] = await asyncio.to_thread(
            outputs.delete_files, outputs.output_dir(comfy_dir(settings)), job["outputs"]
        )
    else:
        files["failed"] = len(job["outputs"])  # not ours to delete (external backend): left on disk
    request.app.state.history.delete(job_id)
    request.app.state.history.delete_children(job_id)  # a character sheet's per-view renders (their files are in its outputs)
    await asyncio.to_thread(thumbs.remove_for_job, THUMBS_DIR, job_id)
    return {"ok": True, "files_deleted": files["deleted"], "files_kept": files["failed"]}


@app.post("/api/jobs/{job_id}/cancel")
async def cancel_job(job_id: str, request: Request):
    row = request.app.state.history.get(job_id)
    if row and row["mode"] == "charsheet":
        job = await request.app.state.sheets.cancel(job_id)
    elif row and row["mode"] == "xyplot":
        job = await request.app.state.xyplots.cancel(job_id)
    else:
        job = await request.app.state.jobs.cancel(job_id)
    if not job:
        raise HTTPException(404, "Job not found.")
    return job


@app.get("/api/jobs/{job_id}/image/{index}")
async def job_image(job_id: str, index: int, request: Request, size: int | None = None):
    """The full result, or with ?size=384|1024 a cached WebP thumbnail (display only)."""
    job = request.app.state.history.get(job_id)
    if not job or not (0 <= index < len(job["outputs"])):
        raise HTTPException(404, "Image not found.")
    o = job["outputs"][index]  # filename/subfolder come from our own history, never from the client
    comfy: ComfyClient = request.app.state.comfy
    if size is not None:
        if size not in thumbs.SIZES:
            raise HTTPException(422, "Unsupported thumbnail size.")

        async def source() -> bytes | None:
            r = await comfy.send(comfy.view_stream(o["filename"], o["subfolder"], o["type"]))
            return r.content if r.status_code == 200 else None

        path = await thumbs.get_or_create(THUMBS_DIR, job_id, index, size, source)
        if not path:
            raise HTTPException(404, "Image not found.")
        return FileResponse(path, media_type="image/webp", headers={"Cache-Control": "private, max-age=31536000, immutable"})
    upstream = await comfy.send(comfy.view_stream(o["filename"], o["subfolder"], o["type"]), stream=True)
    if upstream.status_code != 200:
        await upstream.aclose()
        raise HTTPException(404, "Image not found.")

    async def body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        except httpx.HTTPError:
            log.warning("image stream interrupted")
        finally:
            await upstream.aclose()

    headers = {"Cache-Control": "private, max-age=31536000, immutable"}
    return StreamingResponse(body(), media_type=upstream.headers.get("content-type", "image/png"), headers=headers)


@app.get("/api/system")
async def system_info(request: Request):
    """This PC's graphics card, driver, CUDA and RAM. `engine_cuda` is what the backend's PyTorch was built for (None while it is offline)."""
    hw = await asyncio.to_thread(sysinfo.hardware)
    pytorch = None
    try:
        pytorch = (await request.app.state.comfy.system_stats()).get("system", {}).get("pytorch_version")
    except ComfyError:
        pass
    return {**hw, "engine_cuda": sysinfo.torch_cuda(pytorch), "pytorch": pytorch}


@app.get("/api/system/temps")
async def system_temps():
    """Live GPU and CPU temperatures in degrees C; a value is null when this PC has no readable sensor for it."""
    return await asyncio.to_thread(sysinfo.temperatures)


@app.get("/api/system/live")
async def system_live():
    """Live load for the header badge: per-card temperature, load and VRAM, CPU load, RAM use. Any value may be null."""
    return await asyncio.to_thread(sysinfo.live)


@app.get("/api/update")
async def update_status(request: Request, refresh: bool = False):
    """Installed and newest version. `can_apply` is true only for the browser on the PC that runs Accio."""
    info = await updates.status(request.app.state.settings, refresh=refresh)
    return {**info, "can_apply": info["available"] and local_trusted(request.app, request.scope)}


@app.post("/api/update/apply", status_code=202)
async def update_apply(request: Request):
    """Start Update.bat in its own window. It stops this server, so only the PC's own browser may ask for it."""
    if not local_trusted(request.app, request.scope):
        raise HTTPException(403, "Updating can only be started from the browser on the PC that runs Accio. Run Update.bat there.")
    info = await updates.status(request.app.state.settings, refresh=True)
    if not info["available"]:
        raise HTTPException(409, "Accio is already up to date.")
    try:
        updates.start_update()
    except OSError:
        raise HTTPException(500, "Could not start the updater. Run Update.bat yourself.") from None
    return {"started": True, "latest": info["latest"]}


@app.get("/api/connection")
async def connection(request: Request):
    """How this server can be reached (settings page: URLs and a QR code to pair a phone)."""
    st = request.app.state
    port, host = getattr(st, "port", int(st.settings["port"])), getattr(st, "host", "127.0.0.1")
    urls = {"local": f"http://127.0.0.1:{port}", "lan": f"http://{lan_ip()}:{port}" if host == "0.0.0.0" else None}
    public = tunnels.state["public_url"] if tunnels.state["mode"] != "local" else None
    best = public or urls["lan"] or urls["local"]
    return {
        "mode": tunnels.state["mode"],
        "status": tunnels.state["status"],
        "public_url": public,
        "urls": urls,
        "qr": await asyncio.to_thread(tunnels.qr_svg_data_uri, best),
        "qr_url": best,
        "auto_unload_minutes": float(st.settings["auto_unload_minutes"]),
    }


@app.get("/api/queue")
async def queue(request: Request):
    q = await request.app.state.comfy.queue()
    return {"running": len(q.get("queue_running", [])), "pending": len(q.get("queue_pending", []))}


@app.get("/api/logs/comfy")
async def comfy_log(request: Request, after: int | None = None):
    """The bundled ComfyUI console output, by byte offset. Not available when an external backend is used."""
    if str(request.app.state.settings["external_comfy_url"]).strip():
        return {"available": False, "offset": 0, "text": "", "reset": False, "external": True}
    return read_log(DATA_DIR / "logs" / "comfyui.log", after)


@app.post("/api/upload")
async def upload(request: Request, kind: str):
    """Raw image body (Content-Type ignored; magic bytes decide). Not re-encoded, to keep parity."""
    if kind not in UPLOAD_KINDS:
        raise HTTPException(422, "Unknown upload kind.")
    limit = int(request.app.state.settings["max_upload_mb"]) * 1024 * 1024
    data = bytearray()
    async for chunk in request.stream():
        data += chunk
        if len(data) > limit:
            raise HTTPException(413, "That image is too large.")
    sniffed = sniff_image(bytes(data[:16]))
    if not sniffed:
        raise HTTPException(415, "Only PNG, JPEG and WebP images are supported.")
    ext, mime = sniffed
    if not image_is_complete(bytes(data), ext):
        raise HTTPException(422, "That image file is incomplete. Save or export it again and retry.")
    if kind == "mask" and not (ext == "png" and png_has_alpha(bytes(data[:32]))):
        raise HTTPException(422, "The mask upload must be an RGBA PNG.")
    name = f"{'mask-' if kind == 'mask' else ''}{uuid.uuid4().hex}.{ext}"
    res = await request.app.state.comfy.upload_image(bytes(data), name, UPLOAD_KINDS[kind], mime)
    await asyncio.to_thread(save_upload_copy, UPLOAD_KINDS[kind], res["name"], bytes(data))
    return {"file": res["name"], "kind": kind}


@app.get("/api/input/{kind}/{file}")
async def input_image(kind: str, file: str, request: Request):
    """Serve back an image this app uploaded (compare slider, reuse). Only our own upload folders, validated names."""
    if kind not in ("media", "image") or not INPUT_NAME.fullmatch(file):
        raise HTTPException(404, "Image not found.")
    local = local_copy(file, UPLOAD_KINDS[kind])  # a photo uploaded for another mode is the same file
    if local:
        return FileResponse(local, headers={"Cache-Control": "private, max-age=31536000, immutable"})
    comfy: ComfyClient = request.app.state.comfy
    upstream = await comfy.send(comfy.view_stream(file, UPLOAD_KINDS[kind], "input"), stream=True)
    if upstream.status_code != 200:
        await upstream.aclose()
        raise HTTPException(404, "Image not found.")

    async def body():
        try:
            async for chunk in upstream.aiter_bytes():
                yield chunk
        except httpx.HTTPError:
            log.warning("input stream interrupted")
        finally:
            await upstream.aclose()

    headers = {"Cache-Control": "private, max-age=31536000, immutable"}
    return StreamingResponse(body(), media_type=upstream.headers.get("content-type", "image/png"), headers=headers)


@app.websocket("/api/ws")
async def ws_endpoint(ws: WebSocket):
    await ws.accept()
    jobs: JobManager = ws.app.state.jobs
    await jobs.add_client(ws)
    try:
        while True:
            await ws.receive_text()  # clients only listen; this detects disconnects
    except WebSocketDisconnect:
        pass
    finally:
        jobs.drop_client(ws)


@app.get("/dev", include_in_schema=False)
async def dev_page():
    return FileResponse(STATIC_DIR / "testpage.html")


@app.get("/xyplot", include_in_schema=False)
async def xyplot_page():
    return FileResponse(STATIC_DIR / "xyplot.html")


class FrontendFiles(StaticFiles):
    """Hashed /assets/* never change, so cache them hard; everything else (index.html, sw.js) must revalidate
    or a browser keeps an old shell that points at chunks a rebuild deleted."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            hashed = path.replace("\\", "/").startswith("assets/")  # Starlette hands over OS-style separators
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable" if hashed else "no-cache"
        return response


if (FRONTEND_DIST / "index.html").is_file():
    app.mount("/", FrontendFiles(directory=FRONTEND_DIST, html=True), name="frontend")  # last, so /api/* wins


# --------------------------------------------------------------------------- entry point

def lan_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def open_browser_when_ready(port: int) -> None:
    """Open the app in the default browser once the server accepts connections (started from Run_Accio.bat)."""

    def wait_then_open() -> None:
        for _ in range(120):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    break
            except OSError:
                time.sleep(0.5)
        else:
            return
        webbrowser.open(f"http://127.0.0.1:{port}")

    threading.Thread(target=wait_then_open, daemon=True).start()


def main() -> None:
    parser = argparse.ArgumentParser(description="Accio Studio server")
    parser.add_argument("--open-browser", action="store_true", help="open the app in the default browser once it is up")
    parser.add_argument("--tunnel", choices=["local", "cloudflare", "tailscale"], default="local")
    parser.add_argument("--host")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    s = load_settings()
    host = args.host or ("0.0.0.0" if s["lan_access"] else "127.0.0.1")
    port = args.port or int(s["port"])
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    app.state.tunnel_mode, app.state.host, app.state.port = args.tunnel, host, port
    tunnels.state["mode"] = args.tunnel
    if args.tunnel != "local":
        login_note = "login required"
    elif host == "0.0.0.0":
        login_note = "no login on this PC; other devices need the password"
    else:
        login_note = "no login needed on this PC"
    print(f"\n  Accio Studio on  http://127.0.0.1:{port}   ({login_note})")
    if host == "0.0.0.0":
        lan = f"http://{lan_ip()}:{port}"
        print(f"  LAN address      {lan}")
        print(tunnels.qr_ascii(lan))
    else:
        print("  Reachable from this PC only. For other devices use the same-network or a tunnel option in Run_Accio.bat.")
    print(f"  ComfyUI backend  {comfy_url(s)}\n", flush=True)
    if args.tunnel == "cloudflare":
        tunnels.run_cloudflare(port)
    elif args.tunnel == "tailscale":
        tunnels.run_tailscale(port)
    if args.open_browser:
        open_browser_when_ready(port)
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
