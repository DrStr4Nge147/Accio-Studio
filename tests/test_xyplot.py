"""XY plots: schema, cell planning, building each cell, grid stitching, history listing, and the group lifecycle (stubbed jobs)."""
import asyncio
import io
import types

import pytest
from PIL import Image
from pydantic import ValidationError

import engine
import xyplot
from history import History
from schemas import JobRequest, XyPlotParams
from test_sheets import StubComfy, StubJobs, settle

LORAS = {"krea2/ep1.safetensors", "krea2\\ep2.safetensors", "ep3.safetensors", "ep4.safetensors"}
CAT = engine.Catalog(loras=set(LORAS))


def mk(variant="standard", **kw):
    base = {"mode": "create", "variant": variant, "prompt": "a cat"}
    base.update(kw.pop("base", {}))
    d = {"mode": "xyplot", "base": base, "x_loras": ["krea2/ep1.safetensors", "krea2\\ep2.safetensors"]}
    d.update(kw)
    return XyPlotParams.model_validate(d)


# ----------------------------------------------------------------------------- schema
def test_schema_ok_and_union():
    r = JobRequest.model_validate({"params": mk().model_dump(mode="json", exclude_unset=True)})
    assert isinstance(r.params, XyPlotParams)

@pytest.mark.parametrize("kw", [
    {"x_loras": ["a", "a"]},
    {"base": {"batch": 2}},
    {"y_axis": "strength"},
    {"y_axis": "strength", "y_strengths": [1], "y_seeds": [1]},
    {"y_axis": "none", "y_seeds": [1]},
    {"y_axis": "seed", "y_strengths": [1]},
    {"x_loras": []},
    {"y_axis": "seed", "y_seeds": list(range(8)), "x_loras": [f"l{i}" for i in range(9)]},
])
def test_schema_rejects(kw):
    with pytest.raises(ValidationError):
        mk(**kw)

def test_schema_64_ok():
    p = mk(y_axis="seed", y_seeds=list(range(4)), x_loras=[f"l{i}" for i in range(16)])
    assert len(xyplot.plan(p, 1)) == 64


# ----------------------------------------------------------------------------- plan
def test_plan_standard_strength():
    p = mk(y_axis="strength", y_strengths=[0.5, 1.0, 1.25], base={"loras": [{"name": "ep3.safetensors", "strength": 0.7}]})
    cells = xyplot.plan(p, 42)
    assert len(cells) == 6
    assert [(c.x, c.y) for c in cells] == [(0, 0), (1, 0), (0, 1), (1, 1), (0, 2), (1, 2)]
    c = cells[0]
    assert (c.x_label, c.y_label) == ("ep1", "0.5") and cells[1].x_label == "ep2" and cells[5].y_label == "1.25"
    assert [e.name for e in c.params.loras] == ["ep3.safetensors", "krea2/ep1.safetensors"]
    assert c.params.loras[1].strength == 0.5 and cells[4].params.loras[1].strength == 1.25
    assert all(c.params.seed == 42 and c.params.seed_variance_seed == 42 for c in cells)
    assert c.params.seed_pass2 is None

def test_plan_x_strength_default():
    p = mk(x_strength=0.8)
    assert all(c.params.loras[-1].strength == 0.8 and c.y_label == "" for c in xyplot.plan(p, 1))

def test_plan_seed_axis_and_base_seeds():
    p = mk(y_axis="seed", y_seeds=[5, 9], base={"seed_variance_seed": 77})
    cells = xyplot.plan(p, 1)
    assert [c.params.seed for c in cells] == [5, 5, 9, 9]
    assert all(c.params.seed_variance_seed == 77 for c in cells)
    assert cells[2].y_label == "9"

def test_plan_detailed():
    p = mk("detailed", y_axis="seed", y_seeds=[5], base={"seed_pass2": 6})
    c = xyplot.plan(p, 1)[0]
    assert (c.params.seed, c.params.seed_pass2, c.params.seed_variance_seed) == (5, 6, 5)
    c = xyplot.plan(mk("detailed"), 11)[0]
    assert (c.params.seed, c.params.seed_pass2) == (11, 11)

def test_plan_prompt_axis_and_label_cut():
    long = "x" * 60
    p = mk(y_axis="prompt", y_prompts=["short", long])
    cells = xyplot.plan(p, 1)
    assert cells[0].params.prompt == "short" and cells[2].params.prompt == long
    assert cells[0].y_label == "short" and cells[2].y_label == "x" * 40 + "…"

def test_plan_moss():
    p = mk("moss", y_axis="seed", y_seeds=[3, 4])
    cells = xyplot.plan(p, 1)
    for c in cells:
        assert c.params.variant == "moss"
        assert not ({"seed_pass2", "seed_variance_seed"} & c.params.model_fields_set)
    assert [c.params.seed for c in cells] == [3, 3, 4, 4]


# ----------------------------------------------------------------------------- building
def lora_names(built, node):
    return [v["lora"] for k, v in built.prompt[node]["inputs"].items() if k.startswith("lora_") and isinstance(v, dict)]

@pytest.mark.parametrize("variant,nodes", [("standard", ["82"]), ("detailed", ["180", "174"]), ("moss", ["341"])])
def test_build_each_variant(variant, nodes):
    p = mk(variant)
    for c in xyplot.plan(p, 123):
        b = engine.build(c.params, CAT)
        for n in nodes:
            assert any(l.endswith("ep1.safetensors") or l.endswith("ep2.safetensors") for l in lora_names(b, n)), (variant, n)
    b = engine.build(xyplot.plan(p, 123)[0].params, CAT)
    assert b.seeds["main" if variant != "detailed" else "pass1"] == 123

def test_build_unknown_lora_and_no_catalog():
    c = xyplot.plan(mk(), 1)[0]
    with pytest.raises(engine.BuildError):
        engine.build(c.params, engine.Catalog(loras={"other"}))
    with pytest.raises(engine.BuildError):
        engine.build(c.params, engine.Catalog())


# ----------------------------------------------------------------------------- stitching
def im(w, h, c=(200, 0, 0)):
    return Image.new("RGB", (w, h), c)

def test_stitch_no_y():
    cells = [(0, 0, "ep1", "", im(100, 80)), (1, 0, "ep2", "", im(120, 60))]
    s = xyplot.stitch_grid(cells, 2, 1)
    lay = xyplot._layout(120, 80, 2, 1, False)
    assert s.size == (lay["w"], lay["h"])
    assert s.size[0] == xyplot.PAD + 2 * (120 + xyplot.PAD)

def test_stitch_with_y_wider_than_without():
    a = [(0, 0, "e", "", im(100, 80)), (0, 1, "e", "", im(100, 80))]
    b = [(0, 0, "e", "1", im(100, 80)), (0, 1, "e", "2", im(100, 80))]
    sa, sb = xyplot.stitch_grid(a, 1, 2), xyplot.stitch_grid(b, 1, 2)
    assert sb.width > sa.width and sb.height == sa.height
    assert sb.height == xyplot._layout(100, 80, 1, 2, True)["h"]

def test_stitch_failed_cell_and_labels_fit():
    cells = [(0, 0, "a" * 200, "p" * 300, im(100, 80)), (1, 0, "ep2", "q", None)]
    s = xyplot.stitch_grid(cells, 2, 1)
    lay = xyplot._layout(100, 80, 2, 1, True)
    assert s.size == (lay["w"], lay["h"])
    # failed slot has text pixels (not pure BG)
    x0 = lay["left"] + 1 * (100 + xyplot.PAD)
    region = s.crop((x0, lay["top"], x0 + 100, lay["top"] + 80))
    assert region.getcolors(10000) is not None and len(region.getcolors(10000)) > 1
    # long labels do not leak outside their slot: pixels between header slots stay BG
    gap = s.crop((lay["left"] + 100, xyplot.PAD, lay["left"] + 100 + xyplot.PAD, xyplot.PAD + lay["head"]))
    assert gap.getcolors() == [(gap.width * gap.height, xyplot.BG)]

def test_stitch_all_failed():
    s = xyplot.stitch_grid([(0, 0, "a", "", None)], 1, 1)
    assert s.width > 0

def test_stitch_downscale():
    cells = [(x, 0, f"e{x}", "", im(2000, 100)) for x in range(10)]
    s = xyplot.stitch_grid(cells, 10, 1)
    assert max(s.size) <= xyplot.MAX_SIDE and s.width > 10000
    cells = [(0, y, "e", str(y), im(100, 3000)) for y in range(8)]
    s = xyplot.stitch_grid(cells, 1, 8)
    assert max(s.size) <= xyplot.MAX_SIDE

def test_grid_png_roundtrip():

    buf = io.BytesIO(); im(50, 40).save(buf, "PNG")
    png = xyplot._grid_png([(0, 0, "a", "", buf.getvalue()), (1, 0, "b", "", None)], 2, 1)
    assert png[:4] == b"\x89PNG"


# ----------------------------------------------------------------------------- history
def test_history_list_excludes_xyplot(tmp_path):
    if True:
        h = History(tmp_path / "h.db")
        def row(i, mode, parent=None, t=0):
            h.create({"id": i, "created_at": t, "mode": mode, "label": "l", "template": "t", "status": "done", "params": {}, "seeds": {}, "parent": parent})
        row("a", "create", t=1); row("x1", "xyplot", t=2); row("x2", "xyplot", t=3); row("kid", "create", parent="x2", t=4)
        assert [j["id"] for j in h.list(10)] == ["a"]
        assert [j["id"] for j in h.list(10, group="edit")] == []
        assert [j["id"] for j in h.list_mode("xyplot", 10)] == ["x2", "x1"]
        assert [j["id"] for j in h.list_mode("xyplot", 1)] == ["x2"]
        assert h.list_mode("charsheet", 10) == []


# ----------------------------------------------------------------------------- lifecycle (stubbed jobs + backend)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(xyplot, "POLL_SECONDS", 0.01)
    h = History(tmp_path / "h.db")
    jobs = StubJobs(h)
    out = tmp_path / "output"
    mgr = xyplot.XyPlotManager(jobs, h, StubComfy(), out)
    return types.SimpleNamespace(h=h, jobs=jobs, mgr=mgr, out=out)


async def run_plot(env, p, statuses=None):
    job = await env.mgr.create(p, CAT, "AccioStudio")
    pid = job["id"]
    settle(env, pid, statuses)
    await asyncio.wait_for(env.mgr._tasks[pid], 10)
    return env.h.get(pid)


def test_plot_stitches_one_grid_and_lists_cells_in_order(env):
    row = asyncio.run(run_plot(env, mk(y_axis="strength", y_strengths=[0.5, 1])))
    assert row["status"] == "done" and row["mode"] == "xyplot" and row["parent"] is None
    assert [o["role"] for o in row["outputs"]] == ["final", "part", "part", "part", "part"]
    assert row["outputs"][0]["label"] == "XY grid"
    assert [o["label"] for o in row["outputs"][1:]] == ["ep1 · 0.5", "ep2 · 0.5", "ep1 · 1", "ep2 · 1"]
    assert (env.out / "AccioStudio" / row["outputs"][0]["filename"]).is_file()
    assert len(env.h.children(row["id"])) == 4
    assert env.h.list(10) == []  # kept out of the app's gallery


def test_failed_cell_is_reported_and_left_blank(env):
    row = asyncio.run(run_plot(env, mk(), {1: "error"}))
    assert row["status"] == "done"
    assert row["warnings"] == ["1 of 2 cells failed and are blank in the grid."]
    assert [o["role"] for o in row["outputs"]] == ["final", "part"]


def test_all_cells_failing_is_an_error(env):
    row = asyncio.run(run_plot(env, mk(), {0: "error", 1: "error"}))
    assert row["status"] == "error" and row["error"] == "boom"


def test_external_backend_keeps_cells_as_plain_images(env):
    env.mgr.out_dir = None
    row = asyncio.run(run_plot(env, mk()))
    assert [o["role"] for o in row["outputs"]] == ["final", "final"]
    assert any("could not be stitched" in w for w in row["warnings"])


def test_unknown_lora_is_rejected_before_anything_is_queued(env):
    with pytest.raises(engine.BuildError):
        asyncio.run(env.mgr.create(mk(x_loras=["missing.safetensors"]), CAT, "AccioStudio"))
    assert env.jobs.n == 0
