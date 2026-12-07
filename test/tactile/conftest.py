"""Leave out tactile modules whose optional dependency is missing, before importing them.

The modules below skip themselves at module level (`pytest.importorskip`) when OpenCV
or rosbags is absent. In the ROS 2 images, ROS's `launch_testing` pytest plugin
imports every module while collecting the directory and only catches `Exception`;
`Skipped` is a `BaseException`, so one such skip used to skip the whole `test/tactile`
package ("1 skipped"), sensor-agnostic tests included. The same plugin answers
`pytest_ignore_collect` first with False, which hides `collect_ignore`, so this is a
`tryfirst` hook of its own (conftest hooks register later and run before it).
"""

import importlib.util
import pathlib
import shutil

import pytest

_NEEDS = {
    "test_reduce_tactile_e2e.py": ("cv2",),
    "test_reduce_tactile_bags.py": ("cv2", "rosbags"),
    "test_reduce_tactile_taxels_bags.py": ("rosbags",),
    "test_vision.py": ("cv2",),
    "test_preview.py": ("cv2",),
    "test_cli.py": ("cv2",),
    "test_pick_clips.py": ("cv2",),
    "test_converters.py": ("cv2",),
    "test_time_local.py": ("cv2",),
}
_HERE = pathlib.Path(__file__).parent
_MISSING = {
    _HERE / name
    for name, modules in _NEEDS.items()
    if any(importlib.util.find_spec(module) is None for module in modules)
}
# Modules that need a program rather than a Python module.
_NEEDS_PROGRAMS = {"test_label_page.py": ("node",)}
_MISSING |= {
    _HERE / name
    for name, programs in _NEEDS_PROGRAMS.items()
    if any(shutil.which(program) is None for program in programs)
}


@pytest.hookimpl(tryfirst=True)
def pytest_ignore_collect(collection_path: pathlib.Path) -> bool | None:
    """Ignore a module whose optional dependency is missing; defer otherwise."""
    return True if collection_path in _MISSING else None
