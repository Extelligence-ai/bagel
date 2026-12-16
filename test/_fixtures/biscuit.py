"""A synthetic two-joint arm log and a stub Biscuit model, for the biscuit_surprise tests.

The arm runs at 20 Hz: each joint follows its command with a first-order lag,
``reading[i+1] = reading[i] + 0.5 * (command[i] - reading[i])``, plus a little sensor
noise. Commands are slow sine waves inside +/-0.8 rad, the range the stub model was
"trained" on (commands near 0 +/- 0.5 rad). Planted on top:

- `BUMP`: `shoulder_lift` reads 0.3 rad off what it was commanded to do (should alarm);
- `FAR_COMMAND`: `shoulder_pan` is commanded to 2.5 rad, far outside the training range,
  and follows it correctly (should come back `ood`, not alarm);
- optionally `SILENT`: the state topic stops publishing (should come back `abstain`).

The stub model is the exact lag dynamics written as an ONNX graph, so on clean data its
forecast error is the sensor noise alone. `write_bundle` packs it into a stub bundle that
`test._fixtures.biscuit_stub` scores behind the gate's `Scorer` protocol, so the gate is
tested without Biscuit installed.
"""

import hashlib
import json
import math
import pathlib

import numpy as np
import onnx
from mcap.writer import Writer
from onnx import TensorProto, helper

EPOCH = 1_700_000_000.0
SECOND_NS = 1_000_000_000
RATE_HZ = 20
DURATION_SECONDS = 60
JOINTS = ["shoulder_pan", "shoulder_lift"]
ALPHA = 0.5
BUMP = (23.0, 25.0)
FAR_COMMAND = (43.0, 46.0)
SILENT = (13.0, 15.0)
HISTORY_STEPS = 6
HORIZON_STEPS = 2
STD = 0.02
MANIFEST_SHA256 = hashlib.sha256(b"stub dataset manifest").hexdigest()

_SCHEMA = {
    "type": "object",
    "properties": {"position": {"type": "array", "items": {"type": "number"}}},
}


def _inside(offset: float, span: tuple[float, float]) -> bool:
    return span[0] <= offset < span[1]


def simulate() -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Times (offsets), commands and measured readings, each ``[steps, joints]``."""
    steps = DURATION_SECONDS * RATE_HZ + 1
    offsets = np.arange(steps) / RATE_HZ
    commands = np.stack(
        [0.8 * np.sin(2 * math.pi * 0.2 * offsets), 0.6 * np.sin(2 * math.pi * 0.13 * offsets)],
        axis=1,
    )
    far = np.array([_inside(o, FAR_COMMAND) for o in offsets])
    commands[far, 0] = 2.5
    truth = np.zeros_like(commands)
    for i in range(1, steps):
        truth[i] = truth[i - 1] + ALPHA * (commands[i - 1] - truth[i - 1])
    noise = 0.004 * np.sin(np.arange(steps)[:, None] * np.array([[1.7, 2.3]]))
    readings = truth + noise
    bump = np.array([_inside(o, BUMP) for o in offsets])
    readings[bump, 1] += 0.3
    return offsets, commands, readings


def write_log(path: pathlib.Path, silent: bool = False) -> pathlib.Path:
    """Write the arm log as a JSON-schema MCAP with `/arm/command` and `/arm/state`."""
    offsets, commands, readings = simulate()
    with open(path, "wb") as stream:
        writer = Writer(stream)
        writer.start()
        schema = writer.register_schema(
            name="arm.Joints", encoding="jsonschema", data=json.dumps(_SCHEMA).encode()
        )
        command_channel = writer.register_channel(
            topic="/arm/command", message_encoding="json", schema_id=schema
        )
        state_channel = writer.register_channel(
            topic="/arm/state", message_encoding="json", schema_id=schema
        )
        for i, offset in enumerate(offsets):
            stamp = int((EPOCH + offset) * SECOND_NS)
            for channel, values in ((command_channel, commands[i]), (state_channel, readings[i])):
                if channel == state_channel and silent and _inside(offset, SILENT):
                    continue
                writer.add_message(
                    channel_id=channel,
                    log_time=stamp,
                    publish_time=stamp,
                    data=json.dumps({"position": [float(v) for v in values]}).encode(),
                )
        writer.finish()
    return path


def write_joint_log(
    path: pathlib.Path, joints: int, rate_hz: float, seconds: float
) -> pathlib.Path:
    """Write a clean lag-following arm log for any joint count and rate (radians).

    Used with a real Biscuit bundle, whose joints and rate come from the bundle.
    """
    steps = int(seconds * rate_hz) + 1
    offsets = np.arange(steps) / rate_hz
    phases = np.arange(joints)[None, :]
    commands = 0.4 * np.sin(2 * math.pi * 0.15 * offsets[:, None] + phases)
    readings = np.zeros_like(commands)
    for i in range(1, steps):
        readings[i] = readings[i - 1] + ALPHA * (commands[i - 1] - readings[i - 1])
    with open(path, "wb") as stream:
        writer = Writer(stream)
        writer.start()
        schema = writer.register_schema(
            name="arm.Joints", encoding="jsonschema", data=json.dumps(_SCHEMA).encode()
        )
        channels = {
            topic: writer.register_channel(topic=topic, message_encoding="json", schema_id=schema)
            for topic in ("/arm/command", "/arm/state")
        }
        for i, offset in enumerate(offsets):
            stamp = int((EPOCH + offset) * SECOND_NS)
            for topic, values in (("/arm/command", commands[i]), ("/arm/state", readings[i])):
                writer.add_message(
                    channel_id=channels[topic],
                    log_time=stamp,
                    publish_time=stamp,
                    data=json.dumps({"position": [float(v) for v in values]}).encode(),
                )
        writer.finish()
    return path


def write_model(path: pathlib.Path, alphas: tuple[float, ...] = (ALPHA,)) -> pathlib.Path:
    """Write the stub forecaster: one ensemble member per lag constant in `alphas`."""
    batch, joints = "batch", len(JOINTS)
    inputs = [
        helper.make_tensor_value_info(name, TensorProto.FLOAT, [batch, steps, joints])
        for name, steps in (
            ("readings", HISTORY_STEPS),
            ("commands", HISTORY_STEPS),
            ("future_commands", HORIZON_STEPS),
        )
    ]
    shape = [batch, len(alphas), HORIZON_STEPS, joints]
    outputs = [helper.make_tensor_value_info(n, TensorProto.FLOAT, shape) for n in ("mean", "std")]
    nodes = []
    constants = {
        "axis1": np.array([1], np.int64),
        "last": np.array(-1, np.int64),
        "zero": np.array(0.0, np.float32),
        "sigma": np.array(STD, np.float32),
    }
    initializers = [
        helper.make_tensor(
            n,
            TensorProto.FLOAT if v.dtype == np.float32 else TensorProto.INT64,
            v.shape,
            v.flatten().tolist(),
        )
        for n, v in constants.items()
    ]
    nodes.append(helper.make_node("Gather", ["readings", "last"], ["r0"], axis=1))
    nodes.append(helper.make_node("Gather", ["commands", "last"], ["c0"], axis=1))
    for k in range(HORIZON_STEPS - 1):
        index = f"k{k}"
        initializers.append(helper.make_tensor(index, TensorProto.INT64, [], [k]))
        nodes.append(helper.make_node("Gather", ["future_commands", index], [f"c{k + 1}"], axis=1))
    members = []
    for m, alpha in enumerate(alphas):
        initializers.append(helper.make_tensor(f"alpha{m}", TensorProto.FLOAT, [], [alpha]))
        previous, steps = "r0", []
        for k in range(HORIZON_STEPS):
            p = f"m{m}s{k}"
            nodes += [
                helper.make_node("Sub", [f"c{k}", previous], [f"{p}_err"]),
                helper.make_node("Mul", [f"{p}_err", f"alpha{m}"], [f"{p}_step"]),
                helper.make_node("Add", [previous, f"{p}_step"], [p]),
                helper.make_node("Unsqueeze", [p, "axis1"], [f"{p}_u"]),
            ]
            previous = p
            steps.append(f"{p}_u")
        nodes.append(helper.make_node("Concat", steps, [f"m{m}"], axis=1))
        nodes.append(helper.make_node("Unsqueeze", [f"m{m}", "axis1"], [f"m{m}_u"]))
        members.append(f"m{m}_u")
    nodes.append(helper.make_node("Concat", members, ["mean"], axis=1))
    nodes.append(helper.make_node("Mul", ["mean", "zero"], ["mean0"]))
    nodes.append(helper.make_node("Add", ["mean0", "sigma"], ["std"]))
    graph = helper.make_graph(nodes, "biscuit_stub", inputs, outputs, initializers)
    model = helper.make_model(graph, opset_imports=[helper.make_opsetid("", 17)])
    model.ir_version = 8
    onnx.checker.check_model(model)
    onnx.save(model, str(path))
    return path


def write_bundle(
    directory: pathlib.Path, alphas: tuple[float, ...] = (ALPHA,), **overrides: object
) -> pathlib.Path:
    """Write a stub bundle: the forecaster, its alarm settings and a bundle.json pinning both.

    `test._fixtures.biscuit_stub.load` reads it; `overrides` replace alarm settings keys.
    """
    directory.mkdir(parents=True, exist_ok=True)
    write_model(directory / "forecaster.onnx", alphas)
    settings = {
        "schema": "biscuit.alarm_settings/0",
        "joints": JOINTS,
        "units": ["rad", "rad"],
        "rate_hz": RATE_HZ,
        "history_steps": HISTORY_STEPS,
        "horizon_steps": HORIZON_STEPS,
        "feature_step_seconds": 0.05,
        "band_half_width": [0.04, 0.04],
        "alarm": {"score_threshold": 0.9999, "k": 2, "n": 3},  # |z| above ~3.9
        "ood": {
            "threshold": 3.0,
            "command_mean": [0.0, 0.0],
            "command_std": [0.5, 0.5],
            "command_novelty_median": 1.0,
        },
        "abstain": {"disagreement_threshold": 1.0},
        "max_reading_age_s": 0.075,  # 1.5 steps: a held reading goes stale at once
        "provenance": {"dataset_manifest_sha256": MANIFEST_SHA256, "code_commit": "stub"},
        **overrides,
    }
    (directory / "alarm_settings.json").write_text(json.dumps(settings), encoding="utf-8")
    files = {
        name: hashlib.sha256((directory / name).read_bytes()).hexdigest()
        for name in ("forecaster.onnx", "alarm_settings.json")
    }
    manifest = {"format": "stub.bundle/0", "files_sha256": files}
    (directory / "bundle.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory
