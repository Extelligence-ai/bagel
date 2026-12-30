"""Find and patch one scalar in a ROS-style params file by a dotted path.

ROS params files mix nested mappings and flat dotted keys, so at every level a path
may match either. A path must resolve to exactly one existing scalar: a typo must
never tune nothing.

Standard library and PyYAML only. The simulator image copies this file, so the host
and the image resolve paths with the same code.
"""

from __future__ import annotations

__all__ = ["PathError", "get", "patch", "render", "resolve"]

_SCALARS = (str, int, float, bool, type(None))


class PathError(ValueError):
    """A path does not name exactly one scalar."""


def _matches(node: object, segments: list[str], trail: tuple[str, ...]) -> list[tuple[str, ...]]:
    if not segments:
        return [trail] if isinstance(node, _SCALARS) else []
    if not isinstance(node, dict):
        return []
    found = []
    for size in range(1, len(segments) + 1):
        key = ".".join(segments[:size])
        if key in node:
            found += _matches(node[key], segments[size:], (*trail, key))
    return found


def resolve(document: object, path: str) -> tuple[str, ...]:
    """Return the keys leading to the one scalar ``path`` names."""
    found = _matches(document, path.split("."), ()) if path else []
    if len(found) != 1:
        count = "no scalar" if not found else f"{len(found)} scalars"
        raise PathError(f"path {path!r} matches {count}; it must match exactly one.")
    return found[0]


def get(document: object, path: str) -> object:
    """Return the scalar ``path`` names."""
    node = document
    for key in resolve(document, path):
        node = node[key]
    return node


def patch(baseline: dict, values: dict[str, object]) -> dict:
    """Return a copy of ``baseline`` with each path set to its value.

    Mappings are copied along each patched path only, so a mapping shared through a
    YAML alias is changed where the path points and nowhere else.
    """
    result = dict(baseline)
    changed: dict[tuple[str, ...], str] = {}
    for path, value in values.items():
        keys = resolve(baseline, path)
        if keys in changed:
            raise PathError(f"paths {changed[keys]!r} and {path!r} name the same value.")
        changed[keys] = path
        node = result
        for key in keys[:-1]:
            node[key] = dict(node[key])
            node = node[key]
        node[keys[-1]] = value
    return result


def render(value: object, kind: str, as_text: str | None = None) -> object:
    """Return ``value`` as the params file must hold it.

    ROS 2 parameters are typed (an int is refused for a double), and some stacks
    take every number as a string (``render: string``).
    """
    if kind == "float":
        value = float(value)
    return str(value) if as_text == "string" else value
