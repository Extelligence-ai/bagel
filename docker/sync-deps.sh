#!/usr/bin/env bash
# One dependency policy for all service images; runtime must not resync it.
set -euo pipefail
dev_mode="$1"
shift
# The package itself (bagel_mcp/) is copied in after this layer, so only the
# locked dependencies are installed here; `uv run` resolves the package from
# the working directory like any other script.
args=(--locked --no-install-project)
if [[ "$dev_mode" != true ]]; then
    args+=(--no-dev)
fi
# Format-, export- and upload-level features every image serves: Rerun export,
# MDF4/CAN sources, GCS/Azure upload tasks, Cloudini pointcloud tasks.
# The ros1 group already includes the legacy reader compatible with NumPy 1.x.
automotive_extra=true
for feature in "$@"; do
    if [[ "$feature" == ros1 ]]; then
        automotive_extra=false
    fi
done
set -- "$@" viz upload cloudini
if [[ "$automotive_extra" == true ]]; then
    set -- "$@" automotive
fi
# JEV_MODE (a Docker build arg) opts the image into the on-robot decision model.
if [[ "${JEV_MODE:-false}" == true ]]; then
    set -- "$@" jev
fi
# TACTILE_MODE (a Docker build arg) opts the image into vision-based tactile
# sensors (pinned headless OpenCV for contact/slip detection).
if [[ "${TACTILE_MODE:-false}" == true ]]; then
    set -- "$@" tactile
fi
# Feature sets are pip extras (`[project.optional-dependencies]`, shared with pip
# users); ros1/ros2 are dependency groups because their native half is apt-only.
# The ROS images also take the `ros` extra: the pure-Python bag backend is the
# default everywhere, the native stack stays for live topics and parity tests.
for feature in "$@"; do
    case "$feature" in
        ros1 | ros2) args+=(--group "$feature" --extra ros) ;;
        *) args+=(--extra "$feature") ;;
    esac
done
uv sync "${args[@]}"
# Fail the build, not the user's tool call, if a shared group did not install.
uv run --no-sync python -c "import rerun, asammdf, cantools, can, wasmtime, azure.storage.blob, google.cloud.storage"
