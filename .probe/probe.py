"""Cross-CPU determinism probe for the synthetic fixture builders (throwaway).

Writes <out>/report.json and <out>/arrays.npz: environment, rebuilt-vs-committed
fixture hashes, per-function output hashes, and pipeline-output hashes on the
committed inputs.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import pathlib
import platform
import sys
import tempfile
import traceback

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
OUT = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else "probe-out").resolve()
OUT.mkdir(parents=True, exist_ok=True)

import numpy as np  # noqa: E402

HAVE_CV2 = importlib.util.find_spec("cv2") is not None
report: dict = {"errors": {}}
arrays: dict[str, np.ndarray] = {}


def h(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()[:16]


def ha(a: np.ndarray) -> str:
    a = np.ascontiguousarray(a)
    return h(f"{a.dtype}{a.shape}".encode() + a.tobytes())


def guard(name):
    def wrap(fn):
        try:
            fn()
        except Exception:  # noqa: BLE001
            report["errors"][name] = traceback.format_exc()[-2000:]
        return fn

    return wrap


# ---- environment ------------------------------------------------------------------
env = {
    "label": os.environ.get("PROBE_LABEL", "local"),
    "machine": platform.machine(),
    "platform": platform.platform(),
    "python": platform.python_version(),
    "numpy": np.__version__,
    "cv2": None,
}
try:
    from numpy._core import _multiarray_umath as mu  # numpy 2
except ImportError:
    from numpy.core import _multiarray_umath as mu  # numpy 1
env["cpu_baseline"] = list(getattr(mu, "__cpu_baseline__", []))
env["cpu_dispatch"] = list(getattr(mu, "__cpu_dispatch__", []))
env["cpu_features_on"] = sorted(k for k, v in getattr(mu, "__cpu_features__", {}).items() if v)
if HAVE_CV2:
    import cv2

    env["cv2"] = cv2.__version__
    env["cv2_simd"] = [line.strip() for line in cv2.getBuildInformation().splitlines() if "CPU/HW" in line or "Dispatched" in line or "Baseline" in line]
try:
    with open("/proc/cpuinfo") as f:
        env["cpu_model"] = next((l.split(":", 1)[1].strip() for l in f if l.startswith("model name")), None)
except OSError:
    env["cpu_model"] = None
report["env"] = env

# ---- primitives ---------------------------------------------------------------------
prim = {}
grid32 = np.linspace(-40, 0, 100_003, dtype=np.float32)
grid64 = grid32.astype(np.float64)
ang32 = np.linspace(-60, 60, 100_003, dtype=np.float32)
for name, fn, x in [
    ("exp_f32", np.exp, grid32),
    ("exp_f64", np.exp, grid64),
    ("sin_f32", np.sin, ang32),
    ("sin_f64", np.sin, ang32.astype(np.float64)),
]:
    y = fn(x)
    prim[name] = ha(y)
    arrays[f"prim/{name}"] = y
rng = np.random.default_rng(20261207)
normals = rng.normal(0.0, 1.0, 100_000)
prim["rng_normal_f64"] = ha(normals)
arrays["prim/rng_normal_f64"] = normals
report["primitives"] = prim

from test.tactile import synthetic_taxels as st  # noqa: E402

FUN = {}


@guard("functions_taxels")
def _taxel_functions():
    for side in (3, 4):
        b = st._blob(side)
        FUN[f"synthetic_taxels._blob({side})"] = ha(b)
        arrays[f"fn/_blob{side}"] = b
    # papillarray_forces over the fixture timeline, same rng as build_papillarray_ros2.
    rng = np.random.default_rng(20261207)
    out = []
    for i in range(int(st.DURATION_S * st.PAPILLARRAY_HZ)):
        t = i / st.PAPILLARRAY_HZ
        out.append(st.papillarray_forces(t, st.PAPILLARRAY_PHASE, rng))
    forces = np.stack(out)
    FUN["synthetic_taxels.papillarray_forces[timeline]"] = ha(forces)
    arrays["fn/papillarray_forces"] = forces
    rng = np.random.default_rng(20261207)
    out = []
    for i in range(int(st.DURATION_S * st.XELA_HZ)):
        t = i / st.XELA_HZ
        for pos in sorted(st.XELA_PHASES):
            out.append(st.xela_values(t, st.XELA_PHASES[pos], rng))
    xv = np.stack(out)
    FUN["synthetic_taxels.xela_values[timeline]"] = ha(xv)
    arrays["fn/xela_values"] = xv


@guard("functions_camera")
def _camera_functions():
    if not HAVE_CV2:
        return
    from test.tactile import synthetic as sy

    rng = np.random.default_rng(20261206)
    frames, blobs, textures = [], [], []
    for i in range(int(sy.DURATION_S * 30)):
        t = i / 30
        frames.append(sy.render(t, sy.DIGIT_PHASE, 48, 36, rng))
    for i in range(int(sy.DURATION_S * 25)):
        t = i / 25 + 0.013
        frames.append(sy.render(t, sy.GELSIGHT_PHASE, 64, 48, rng).ravel()[: 48 * 36 * 3].reshape(36, 48, 3))
    fr = np.stack(frames)
    FUN["synthetic.render[timeline,uint8]"] = ha(fr)
    arrays["fn/render_uint8"] = fr
    # The float parts of render, one pressed frame.
    w, hgt = 64, 48
    y, x = np.mgrid[0:hgt, 0:w].astype(np.float32)
    cx, cy, radius = 0.3 * w, 0.5 * hgt, 0.18 * w
    blob = np.exp(-((x - cx) ** 2 + (y - cy) ** 2) / (2 * radius**2))
    texture = 0.5 + 0.5 * np.sin((x - cx) * 1.3) * np.sin((y - cy) * 1.1)
    FUN["synthetic.render.blob(np.exp f32)"] = ha(blob)
    FUN["synthetic.render.texture(np.sin f32)"] = ha(texture)
    arrays["fn/render_blob"] = blob
    arrays["fn/render_texture"] = texture
    from bagel_mcp.tactile import images

    jpg = images.ros2_compressed(0, "g", fr[0], "jpeg")["data"]
    FUN["images.ros2_compressed(jpeg, one frame)"] = h(jpg)


report["functions"] = FUN

# ---- fixtures: rebuild and compare with committed --------------------------------------
FIX = {}
tmp = pathlib.Path(tempfile.mkdtemp())


def compare(name: str, built: pathlib.Path, committed: pathlib.Path) -> None:
    b, c = built.read_bytes(), committed.read_bytes()
    FIX[name] = {"rebuilt": h(b), "committed": h(c), "identical": b == c}
    (OUT / "fixtures").mkdir(exist_ok=True)
    (OUT / "fixtures" / built.name).write_bytes(b)


@guard("fixtures_taxels")
def _fix_taxels():
    compare("test/tactile xela_ros2", st.build_xela(tmp / "synthetic_xela_ros2.mcap"), st.XELA_FIXTURE)
    compare("test/tactile papillarray_ros1", st.build_papillarray(tmp / "synthetic_papillarray_ros1.mcap"), st.PAPILLARRAY_FIXTURE)
    compare("test/tactile papillarray_ros2", st.build_papillarray_ros2(tmp / "synthetic_papillarray_ros2.mcap"), st.PAPILLARRAY_ROS2_FIXTURE)


@guard("fixtures_camera")
def _fix_camera():
    if not HAVE_CV2:
        return
    from test.tactile import synthetic as sy

    compare("test/tactile synthetic_tactile", sy.build(tmp / "synthetic_tactile.mcap"), sy.FIXTURE)


@guard("fixtures_nl")
def _fix_nl():
    spec = importlib.util.spec_from_file_location("nlfix", ROOT / ".probe" / "nl" / "build_nl_eval_fixtures.py")
    nl = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(nl)
    committed = ROOT / ".probe" / "nl" / "fixtures"
    compare("evals/nl xela_b", nl.build_xela_idle(tmp / "synthetic_xela_b_ros2.mcap"), committed / "synthetic_xela_b_ros2.mcap")
    compare("evals/nl papillarray_b", nl.build_papillarray_idle(tmp / "synthetic_papillarray_b_ros2.mcap"), committed / "synthetic_papillarray_b_ros2.mcap")
    for run in (1, 2, 3, 4):
        name = f"synthetic_xela_campaign_run{run}_ros2.mcap"
        compare(f"evals/nl campaign_run{run}", nl.build_campaign_run(run, tmp / name), committed / name)


report["fixtures"] = FIX

# ---- pipeline outputs on the committed inputs ----------------------------------------
PIPE = {}


def _table_digest(path: pathlib.Path) -> dict:
    import pyarrow.parquet as pq

    t = pq.read_table(path, partitioning=None)
    out = {}
    for col in t.column_names:
        if col in ("created_at_ns", "run_id", "pipeline_run_id", "source_path", "output_path"):
            continue
        out[col] = h(json.dumps(t.column(col).to_pylist(), default=str).encode())
    return out


def _messages_digest(path: pathlib.Path) -> str:
    from mcap.reader import make_reader

    d = hashlib.sha256()
    with open(path, "rb") as s:
        for schema, channel, message in make_reader(s).iter_messages(log_time_order=True):
            d.update(channel.topic.encode() + str(message.log_time).encode() + message.data)
    return d.hexdigest()[:16]


def run_pipeline(name: str, fixture: pathlib.Path, module: str, args: dict) -> None:
    from bagel_mcp.pipeline import base
    from bagel_mcp.settings import settings

    art = tmp / f"art-{name.replace('/', '_').replace(' ', '_')}"
    settings.ARTIFACT_DIRECTORY = str(art)
    config = {
        "name": "probe",
        "site": "lab",
        "asset": "gripper",
        "path": str(fixture),
        "allow_failure": False,
        "cadence": {"topic": "/robot/status", "when": "once_at_end"},
        "tasks": [{"module": module, "args": args}],
    }
    produced = base.Pipeline.build(config).run_all()
    res = {"mcap_messages": _messages_digest(produced[0])}
    for p in produced:
        if p.suffix == ".parquet":
            res[p.name.split(".")[-2]] = _table_digest(p)
    PIPE[name] = res


@guard("pipeline_taxels")
def _pipe_taxels():
    run_pipeline(
        "taxels xela",
        st.XELA_FIXTURE,
        "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
        {"sensors": [{"topic": "/xServTopic", "sensor_model": "xela_uskin", "sensor_id": "XELA-L-{sensor_pos}"}]},
    )
    run_pipeline(
        "taxels papillarray_ros2",
        st.PAPILLARRAY_ROS2_FIXTURE,
        "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
        {"sensors": [{"topic": "/hub_0/sensor_0", "sensor_model": "papillarray", "sensor_id": "PTS-0042"}]},
    )
    committed = ROOT / ".probe" / "nl" / "fixtures"
    run_pipeline(
        "nl campaign run4 reduce",
        committed / "synthetic_xela_campaign_run4_ros2.mcap",
        "bagel_mcp.pipeline.tasks.reduce.tactile_taxels",
        {
            "sensors": [{"topic": "/xServTopic", "sensor_model": "xela_uskin", "sensor_id": "nl_eval_xela_{sensor_pos}"}],
            "pre_seconds": 0.5,
            "post_seconds": 0.5,
            "drop_other_topics": True,
            "recalibrate": True,
        },
    )
    PIPE["nl campaign run4 reduce"]["committed_reduced_messages"] = _messages_digest(
        committed / "synthetic_xela_campaign_reduced_ros2.mcap"
    )


@guard("pipeline_camera")
def _pipe_camera():
    if not HAVE_CV2:
        return
    from test.tactile import synthetic as sy

    run_pipeline(
        "camera synthetic_tactile",
        sy.FIXTURE,
        "bagel_mcp.pipeline.tasks.reduce.tactile",
        {
            "sensors": [
                {"topic": "/digit/image_raw", "sensor_model": "digit", "sensor_id": "D1"},
                {"topic": "/gelsight/image/compressed", "sensor_model": "gelsight_markers", "sensor_id": "G1"},
            ]
        },
    )


report["pipelines"] = PIPE
np.savez(OUT / "arrays.npz", **{k.replace("/", "__"): v for k, v in arrays.items()})
(OUT / "report.json").write_text(json.dumps(report, indent=1, sort_keys=True))
print(json.dumps({k: report[k] for k in ("env", "primitives", "functions", "fixtures")}, indent=1))
print("ERRORS:", list(report["errors"]))
