"""provenance.atomic: the journal writer moved out of delivery.main, bytes unchanged."""

from __future__ import annotations

import math
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from bagel_mcp.provenance import atomic as neutral

VALUE = {"b": [1, 2.5, None, True], "a": {"z": "é", "y": "x/y"}, "target_id": "tgt_0"}
# json.dump(sort_keys=True, allow_nan=False) with default separators and ASCII escaping:
# the exact bytes robots in the field already have on disk. Not `canonical`.
EXPECTED = b'{"a": {"y": "x/y", "z": "\\u00e9"}, "b": [1, 2.5, null, true], "target_id": "tgt_0"}'


def test_journal_bytes_are_unchanged(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    neutral.atomic_write(path, VALUE)
    assert path.read_bytes() == EXPECTED


def test_journal_mode_is_0600_and_no_temporary_is_left(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    neutral.atomic_write(path, VALUE)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_replacement_is_whole_file(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    neutral.atomic_write(path, {"long": "x" * 100})
    neutral.atomic_write(path, {"a": 1})
    assert path.read_bytes() == b'{"a": 1}'


@pytest.mark.parametrize("bad", [math.nan, math.inf, -math.inf])
def test_nonfinite_values_are_rejected(tmp_path: Path, bad: float) -> None:
    path = tmp_path / "state.json"
    neutral.atomic_write(path, {"ok": 1})
    with pytest.raises(ValueError):
        neutral.atomic_write(path, {"bad": bad})
    assert path.read_bytes() == b'{"ok": 1}'  # the previous journal survives


def test_every_import_path_is_the_same_function_object() -> None:
    from bagel_mcp.pipeline.tasks.upload import fleet
    from bagel_mcp.sink.publish.applications import main as applications_main
    from bagel_mcp.sink.publish.applications import runtime
    from bagel_mcp.sink.publish.delivery import main

    assert main.atomic is neutral.atomic_write
    assert applications_main.atomic is neutral.atomic_write
    assert runtime.atomic is neutral.atomic_write
    assert fleet.atomic is neutral.atomic_write


def test_neutral_module_imports_only_the_standard_library() -> None:
    code = (
        "import sys; before = set(sys.modules); "
        "import bagel_mcp.provenance.atomic; "
        "new = {m.split('.')[0] for m in set(sys.modules) - before}; "
        "print(sorted(m for m in new if m != 'bagel_mcp' and m not in sys.stdlib_module_names))"
    )
    result = subprocess.run(  # noqa: S603 -- fixed interpreter and code
        [sys.executable, "-c", code], capture_output=True, text=True, check=True
    )
    assert result.stdout.strip() == "[]"
