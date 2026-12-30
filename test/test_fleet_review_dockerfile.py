"""Guards for docker/Dockerfile.fleet-review (PR #326 review).

A Docker COPY merges into an existing directory and never deletes, so the review
image must clear the platform image's source before copying this branch's, and it
must not default its base to its own output tag (each rebuild would otherwise
layer onto the previous review image and keep stale modules).
"""

import pathlib
import re

DOCKERFILE = pathlib.Path(__file__).resolve().parents[1] / "docker" / "Dockerfile.fleet-review"
REVIEW_TAG = "bagel-fleet-delivery:review"


def _instructions() -> list[str]:
    text = DOCKERFILE.read_text().replace("\\\n", " ")
    return [line.strip() for line in text.splitlines() if line.strip() and not line.startswith("#")]


def test_base_image_has_no_default_and_never_the_review_tag() -> None:
    args = [line for line in _instructions() if re.match(r"ARG\s+BAGEL_BASE\b", line)]
    assert args == ["ARG BAGEL_BASE"]
    assert REVIEW_TAG not in DOCKERFILE.read_text()


def test_source_trees_are_removed_before_they_are_copied() -> None:
    lines = _instructions()
    rm = next(i for i, line in enumerate(lines) if re.match(r"RUN\s+rm\s+-rf\b", line))
    removed = set(lines[rm].split()[3:])
    assert {"./bagel_mcp", "./doc"} <= removed
    copies = [
        i for i, line in enumerate(lines) if re.match(r"COPY\b.*\s(bagel_mcp|doc)\s+\./\1$", line)
    ]
    assert len(copies) == 2
    assert all(rm < i for i in copies)
