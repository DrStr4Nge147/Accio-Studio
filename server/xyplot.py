"""XY plot: compare LoRA files (typically one per training epoch) on the same prompt and seed.

Every cell is an ordinary Create job (Krea 2 Standard / Detailed, or MOSS), so no new ComfyUI graph exists. This module only
(1) plans one job per cell, (2) follows them as a group and (3) stitches the renders into one labeled grid.

X axis: the LoRA files. Y axis (optional): LoRA strength, seed or prompt. The seeds are fixed for every cell, so only the axis
values change between pictures.

Like a character sheet, the plot is a parent row in the history ("xyplot"); its cell renders are child rows (`parent` set),
hidden from the gallery and listed in the plot as extra outputs (role "part").
"""
from __future__ import annotations

import asyncio
import io
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

import engine
from comfy import ComfyError
from schemas import CreateParams, LoraEntry, XyPlotParams
from sheets import BG, CAPTION, PAD, POLL_SECONDS, TERMINAL, SheetManager, _font, _png

log = logging.getLogger("accio.xyplot")

MAX_SIDE = 16000  # a bigger grid is scaled down
PROMPT_LABEL_CHARS = 40
MIN_FONT = 10


@dataclass
class Cell:
    x: int
    y: int
    x_label: str
    y_label: str
    params: CreateParams


def lora_label(name: str) -> str:
    """A LoRA's file name without folders or extension (the name may use "/" or "\\")."""
    base = name.replace("\\", "/").rsplit("/", 1)[-1]
    return base.rsplit(".", 1)[0] if "." in base else base


def _y_values(p: XyPlotParams) -> list[Any]:
    return {"strength": p.y_strengths, "seed": p.y_seeds, "prompt": p.y_prompts}.get(p.y_axis, [])


def _y_label(axis: str, value: Any) -> str:
    if axis == "strength":
        return f"{value:g}"
    if axis == "seed":
        return str(value)
    if axis == "prompt":
        return value if len(value) <= PROMPT_LABEL_CHARS else value[:PROMPT_LABEL_CHARS] + "…"
    return ""


def plan(p: XyPlotParams, seed: int) -> list[Cell]:
    """One cell per (y, x), row-major (y outer, x inner). Each child is validated as a CreateParams of its own."""
    base = p.base
    ys: list[Any] = _y_values(p) or [None]
    cells: list[Cell] = []
    for yi, yv in enumerate(ys):
        cell_seed = yv if p.y_axis == "seed" else seed
        for xi, lora in enumerate(p.x_loras):
            # Rebuild from the fields the client really sent: MOSS rejects Krea-only keys that merely carry a default value.
            d = base.model_dump(mode="json", exclude_unset=True)
            strength = yv if p.y_axis == "strength" else p.x_strength
            loras = [e.model_dump(mode="json") for e in base.loras]
            loras.append(LoraEntry(name=lora, strength=strength, on=True, target="both").model_dump(mode="json"))
            d["loras"] = loras
            d["seed"] = cell_seed
            if p.y_axis == "prompt":
                d["prompt"] = yv
            if base.variant == "detailed":
                d["seed_pass2"] = base.seed_pass2 if base.seed_pass2 is not None else cell_seed
            if base.variant in ("standard", "detailed") and base.seed_variance:
                d["seed_variance_seed"] = base.seed_variance_seed if base.seed_variance_seed is not None else cell_seed
            cells.append(Cell(xi, yi, lora_label(lora), _y_label(p.y_axis, yv), CreateParams.model_validate(d)))
    return cells


# --------------------------------------------------------------------------- stitching


def _fit(draw: ImageDraw.ImageDraw, text: str, max_w: int, size: int) -> tuple[ImageFont.ImageFont, str]:
    """A font and text that fit `max_w`: the font shrinks first, then the text is cut with an ellipsis."""
    max_w = max(1, max_w)
    while True:
        font = _font(size)
        if draw.textlength(text, font=font) <= max_w:
            return font, text
        if size > MIN_FONT:
            size -= 1
            continue
        cut = text
        while len(cut) > 1 and draw.textlength(cut + "…", font=font) > max_w:
            cut = cut[:-1]
        return font, cut + "…"


def _layout(cw: int, ch: int, nx: int, ny: int, has_y: bool) -> dict[str, int]:
    fs = max(14, min(40, round(cw * 0.04)))
    head = round(fs * 1.8)
    ycol = max(140, min(400, round(cw * 0.3))) if has_y else 0
    left = PAD + (ycol + PAD if has_y else 0)
    top = PAD + head + PAD
    return {"fs": fs, "head": head, "ycol": ycol, "left": left, "top": top, "w": left + nx * (cw + PAD), "h": top + ny * (ch + PAD)}


def stitch_grid(cells: list[tuple[int, int, str, str, Image.Image | None]], nx: int, ny: int) -> Image.Image:
    """The cells in a grid: x labels in a header row, y labels in a column on the left (left out when no cell has a y label).
    A cell is (x, y, x_label, y_label, image); a None image is a failed cell and is left blank with the word "failed".
    Cells are centred at their own size in equal slots; a grid over MAX_SIDE px is scaled down uniformly."""
    has_y = any(c[3] for c in cells)
    shown = {(c[0], c[1]): c for c in cells}
    images = {k: c[4].convert("RGB") for k, c in shown.items() if c[4] is not None}
    scale = 1.0
    for _ in range(6):
        scaled = images if scale == 1.0 else {
            k: im.resize((max(1, round(im.width * scale)), max(1, round(im.height * scale))), Image.LANCZOS) for k, im in images.items()
        }
        cw = max((im.width for im in scaled.values()), default=512)
        ch = max((im.height for im in scaled.values()), default=512)
        lay = _layout(cw, ch, nx, ny, has_y)
        if max(lay["w"], lay["h"]) <= MAX_SIDE:
            break
        scale *= MAX_SIDE / max(lay["w"], lay["h"]) * 0.99
    sheet = Image.new("RGB", (lay["w"], lay["h"]), BG)
    draw = ImageDraw.Draw(sheet)
    x_labels: dict[int, str] = {}
    y_labels: dict[int, str] = {}
    for (xi, yi), c in shown.items():
        x_labels.setdefault(xi, c[2])
        y_labels.setdefault(yi, c[3])
    for xi in range(nx):
        x0 = lay["left"] + xi * (cw + PAD)
        font, text = _fit(draw, x_labels.get(xi, ""), cw, lay["fs"])
        draw.text((x0 + cw // 2, PAD + lay["head"] // 2), text, fill=CAPTION, font=font, anchor="mm")
    if has_y:
        for yi in range(ny):
            font, text = _fit(draw, y_labels.get(yi, ""), lay["ycol"], lay["fs"])
            draw.text((PAD + lay["ycol"] // 2, lay["top"] + yi * (ch + PAD) + ch // 2), text, fill=CAPTION, font=font, anchor="mm")
    for yi in range(ny):
        for xi in range(nx):
            x0 = lay["left"] + xi * (cw + PAD)
            y0 = lay["top"] + yi * (ch + PAD)
            im = scaled.get((xi, yi))
            if im is not None:
                sheet.paste(im, (x0 + (cw - im.width) // 2, y0 + (ch - im.height) // 2))
            else:
                font, text = _fit(draw, "failed", cw, lay["fs"])
                draw.text((x0 + cw // 2, y0 + ch // 2), text, fill=CAPTION, font=font, anchor="mm")
    return sheet


def _grid_png(items: list[tuple[int, int, str, str, bytes | None]], nx: int, ny: int) -> bytes:
    cells: list[tuple[int, int, str, str, Image.Image | None]] = []
    for x, y, xl, yl, data in items:
        im = Image.open(io.BytesIO(data)) if data else None
        if im is not None:
            im.load()
        cells.append((x, y, xl, yl, im))
    return _png(stitch_grid(cells, nx, ny))


# --------------------------------------------------------------------------- orchestration


class XyPlotManager(SheetManager):
    """Creates XY plots and follows their per-cell jobs. Same constructor, cancel, stop and fetch as the character-sheet
    manager; `out_dir` is the bundled backend's output folder, or None when Accio does not own it (no grid is written then)."""

    async def create(self, p: XyPlotParams, cat: engine.Catalog, prefix: str) -> dict[str, Any]:  # type: ignore[override]
        seed = p.base.seed if p.base.seed is not None else engine.default_seed()
        cells = plan(p, seed)
        # Build everything first: a bad setting or an unknown LoRA is reported before anything is queued.
        builts = [engine.build(c.params, cat, output_prefix=prefix) for c in cells]
        pid = uuid.uuid4().hex
        n = len(cells)
        dumped = p.model_dump(mode="json")
        row = {
            "id": pid,
            "created_at": time.time(),
            "mode": "xyplot",
            "label": "Create · XY plot",
            "template": "xyplot",
            "status": "running",
            "params": dumped,
            "seeds": {"main": seed},
            "warnings": [],
        }
        self.history.create(row)
        self.jobs.live[pid] = {"node": "xyplot", "class": "XyPlot", "step": 0, "max": n}
        submitted: list[str] = []
        try:
            for c, b in zip(cells, builts):
                job = await self.jobs.submit(b, c.params.model_dump(mode="json"), parent=pid)
                submitted.append(job["id"])
        except Exception:
            for jid in submitted:
                await self.jobs.cancel(jid)
            self.history.finish(pid, "error", error="Couldn't queue every cell of the XY plot.")
            self.jobs.live.pop(pid, None)
            raise
        meta = {jid: {"x": c.x, "y": c.y, "x_label": c.x_label, "y_label": c.y_label} for jid, c in zip(submitted, cells)}
        self.history.update(pid, params={**dumped, "_cells": meta})
        self._start(pid)
        await self.jobs._broadcast_job(pid)
        return self.jobs.public(pid)  # type: ignore[return-value]

    async def resume(self) -> None:
        """After a server restart: pick up XY plots that were still running."""
        for job in self.history.active():
            if job["mode"] == "xyplot" and job["id"] not in self._tasks:
                self._start(job["id"])

    async def _watch(self, pid: str) -> None:
        try:
            while True:
                kids = self.history.children(pid)
                finished = sum(k["status"] in TERMINAL for k in kids)
                if not kids or finished == len(kids):
                    break
                live = self.jobs.live.setdefault(pid, {})
                live.update(node="xyplot", **{"class": "XyPlot"}, step=finished, max=len(kids))
                ahead = [self.jobs.live.get(k["id"], {}).get("queue_ahead") for k in kids if k["status"] in ("queued", "running")]
                ahead = [a for a in ahead if a is not None]
                live["queue_ahead"] = min(ahead) if ahead else 0
                await self.jobs._broadcast_job(pid)
                await asyncio.sleep(POLL_SECONDS)
            await self._finish(pid, kids)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("xy plot %s failed", pid)
            self.history.finish(pid, "error", error="The XY plot couldn't be finished.")
            await self.jobs._broadcast_job(pid)
        finally:
            self.jobs.live.pop(pid, None)
            self._tasks.pop(pid, None)
            self._cancelled.discard(pid)

    async def _finish(self, pid: str, kids: list[dict[str, Any]]) -> None:
        job = self.history.get(pid)
        meta = job["params"].get("_cells", {})
        done = [k for k in kids if k["status"] == "done" and k["outputs"]]
        parts = [(k, next((o for o in k["outputs"] if o["role"] == "final"), k["outputs"][0])) for k in done]
        parts.sort(key=lambda kp: (meta.get(kp[0]["id"], {}).get("y", 0), meta.get(kp[0]["id"], {}).get("x", 0)))
        warnings: list[str] = []
        failed = len(kids) - len(done)
        if failed and pid not in self._cancelled:
            warnings.append(f"{failed} of {len(kids)} cells failed and are blank in the grid.")
        outputs: list[dict[str, Any]] = []
        if self.out_dir is not None and parts:
            outputs += await self._stitched(pid, parts, meta, warnings)
        elif parts:
            warnings.append("The grid could not be stitched because Accio does not own this backend's output folder. The cells are shown on their own.")
        stitched = bool(outputs)
        for k, o in parts:
            v = meta.get(k["id"], {})
            label = f"{v.get('x_label', 'Cell')} · {v['y_label']}" if v.get("y_label") else v.get("x_label", "Cell")
            outputs.append({**o, "role": "part" if stitched else "final", "label": label})
        if pid in self._cancelled:
            self.history.finish(pid, "cancelled", outputs=outputs, warnings=warnings)
        elif not parts:
            err = next((k["error"] for k in kids if k["error"]), None) or "No cell could be made."
            self.history.finish(pid, "error", error=err, warnings=warnings)
        else:
            self.history.finish(pid, "done", outputs=outputs, warnings=warnings)
        await self.jobs._broadcast_job(pid)

    async def _stitched(self, pid: str, parts: list[tuple[dict, dict]], meta: dict, warnings: list[str]) -> list[dict[str, Any]]:
        """The labeled grid, or nothing (with a warning) when it cannot be made. Failed cells stay blank in it."""
        fetched: dict[str, bytes | None] = {}
        for k, o in parts:
            try:
                fetched[k["id"]] = await self._fetch(o)
            except ComfyError:
                fetched[k["id"]] = None
        if not any(fetched.values()):
            return []
        items = [
            (v["x"], v["y"], v["x_label"], v["y_label"], fetched.get(jid))
            for jid, v in sorted(meta.items(), key=lambda kv: (kv[1]["y"], kv[1]["x"]))
        ]
        nx, ny = max(i[0] for i in items) + 1, max(i[1] for i in items) + 1
        try:
            png = await asyncio.to_thread(_grid_png, items, nx, ny)
            return [await asyncio.to_thread(self._save, pid, png)]  # type: ignore[call-arg]
        except Exception:
            log.exception("stitching the XY grid failed")
            warnings.append("The grid could not be stitched; its cells are shown on their own.")
            return []

    def _save(self, pid: str, png: bytes) -> dict[str, Any]:  # type: ignore[override]
        sub = "AccioStudio"
        folder = (self.out_dir / sub).resolve()  # type: ignore[operator]
        folder.mkdir(parents=True, exist_ok=True)
        name = f"xyplot_{pid[:8]}.png"
        (folder / name).write_bytes(png)
        return {"node": "xyplot", "role": "final", "filename": name, "subfolder": sub, "type": "output", "label": "XY grid"}
