"""Code identity of a run: Bagel version, commit, dirty state, CPU and output-shaping libs.

Git is read per run (a long-lived server's checkout can change), only when a
``.git`` exists at the package source root, with a short timeout and
``GIT_OPTIONAL_LOCKS=0`` so it never takes the index lock. A timeout, failure or
missing ``git`` means *unknown*, never clean.

The platform is always part of the identity: the CPU architecture
(``platform.machine()``) and the OS (``platform.system()``). Float kernels give last-bit
different outputs across them (numpy's SIMD ``np.exp`` on x86_64 vs arm64; OpenCV's
Farneback on Linux arm64 vs macOS arm64), so the same inputs on two platforms are two
runs. Names are recorded as the OS reports them, not normalized: macOS ``arm64`` and
Linux ``aarch64`` are different platforms with different outputs.
"""

from __future__ import annotations

import hashlib
import os
import platform
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from importlib import metadata
from pathlib import Path

GIT_TIMEOUT_SECONDS = 2.0
PACKAGE = "bagel_mcp"
UNTRACKED_FILE_CAP = 16 * 1024 * 1024
UNTRACKED_TOTAL_CAP = 64 * 1024 * 1024
UNTRACKED_TOO_LARGE = "untracked_too_large"
# Libraries whose versions shape output bytes; recorded in the identity when no
# immutable build id pins them (an image build pins them through its build id),
# and in the detail always.
OUTPUT_LIBS = ("duckdb", "pyarrow", "numpy", "opencv-python-headless")


@dataclass(frozen=True)
class CodeIdentity:
    """Identity-bearing code fields, plus detail kept outside the identity."""

    identity: dict
    detail: dict = field(default_factory=dict)

    @property
    def known_clean(self) -> bool:
        """True only for a known commit with a clean tree (or an immutable build)."""
        return bool(self.identity.get("vcs_ref")) and self.identity.get("dirty") is False


def package_root() -> Path | None:
    """Return the source checkout root when it is a git work tree, else None."""
    import bagel_mcp

    root = Path(bagel_mcp.__file__).resolve().parent.parent
    return root if (root / ".git").exists() else None


def bagel_version() -> str:
    """Return the installed distribution version."""
    try:
        return metadata.version("bagel-mcp")
    except metadata.PackageNotFoundError:
        return "unknown"


def machine() -> str:
    """Return the CPU architecture as the OS reports it (``x86_64``, ``arm64``, ...)."""
    return platform.machine() or "unknown"


def system() -> str:
    """Return the OS as Python reports it (``Linux``, ``Darwin``, ``Windows``, ...)."""
    return platform.system() or "unknown"


def detail_of(libs: dict[str, str]) -> dict:
    """Return the code detail every attempt records: platform and lib versions."""
    return {"machine": machine(), "system": system(), "libs": libs}


def output_libs() -> dict[str, str]:
    """Return installed versions of the output-shaping libraries."""
    found = {}
    for name in OUTPUT_LIBS:
        try:
            found[name] = metadata.version(name)
        except metadata.PackageNotFoundError:
            continue
    return found


def git(root: Path, *args: str) -> bytes | None:
    """Run one read-only git command; None on any failure or timeout."""
    try:
        result = subprocess.run(  # noqa: S603 -- fixed executable, no shell, our arguments
            ["git", "-C", str(root), *args],  # noqa: S607 -- git resolved from PATH by design
            capture_output=True,
            timeout=GIT_TIMEOUT_SECONDS,
            env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"},
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout if result.returncode == 0 else None


def dirty_state(root: Path) -> tuple[bool | None, str | None]:
    """Return (dirty, dirty_digest) for the package in a checkout; (None, None) if unknown.

    Scoped to the package directory. The digest covers ``git diff HEAD --binary``
    and every untracked, non-ignored file (path and streamed content), which
    ``git diff HEAD`` misses. Untracked files are never read wholly into memory:
    past the per-file or total cap the digest is the ``untracked_too_large``
    marker instead of reading further (still dirty, never reproducible).
    """
    scope = PACKAGE
    status = git(root, "status", "--porcelain", "--untracked-files=no", "--", scope)
    untracked = git(root, "ls-files", "--others", "--exclude-standard", "-z", "--", scope)
    if status is None or untracked is None:
        return None, None
    paths = sorted(p for p in untracked.split(b"\0") if p)
    if not status.strip() and not paths:
        return False, None
    diff = git(root, "diff", "HEAD", "--binary", "--", scope)
    if diff is None:
        return True, None
    from bagel_mcp.provenance.fingerprint import sha256_file

    digest = hashlib.sha256(b"diff\0" + diff)
    total = 0
    for relative in paths:
        path = root / os.fsdecode(relative)
        digest.update(b"untracked\0" + relative + b"\0")
        try:
            size = path.stat().st_size
            total += size
            if size > UNTRACKED_FILE_CAP or total > UNTRACKED_TOTAL_CAP:
                return True, UNTRACKED_TOO_LARGE
            digest.update(bytes.fromhex(sha256_file(path)))
        except OSError:
            digest.update(b"unreadable")
    return True, digest.hexdigest()


def unknown() -> CodeIdentity:
    """Return a code identity that claims nothing (never reproducible)."""
    try:
        version = bagel_version()
    except Exception:
        version = "unknown"
    try:
        arch = machine()
    except Exception:
        arch = "unknown"
    try:
        os_name = system()
    except Exception:
        os_name = "unknown"
    try:
        libs = output_libs()
    except Exception:
        libs = {}
    identity = {
        "bagel_version": version,
        "vcs_ref": None,
        "dirty": None,
        "dirty_digest": None,
        "libs": None,
        "machine": arch,
        "system": os_name,
    }
    detail = {"machine": arch, "system": os_name, "libs": libs}
    return CodeIdentity(identity=identity, detail=detail)


def safe_current(build: Callable[[], dict | None] | dict | None = None) -> CodeIdentity:
    """Return ``current(build)``, or an unknown identity if computing it fails.

    ``build`` may be ``build_provenance`` itself, so its own failure is guarded too.
    Capture preparation must never fail because provenance could not be computed.
    """
    try:
        return current(build=build() if callable(build) else build)
    except Exception:
        return unknown()


def current(build: dict | None = None, root: Path | None | bool = True) -> CodeIdentity:
    """Return the code identity of this process.

    ``build`` is ``build_provenance()`` (``{"build_id", "vcs_ref"?}`` or None).
    ``root`` defaults to the package checkout (pass None for "no .git").
    """
    if root is True:
        root = package_root()
    build = build or {}
    # An immutable build id is identity: it is the reason library versions can be
    # left out, so two builds of one commit never share a key.
    identity: dict = {
        "bagel_version": bagel_version(),
        "build_id": build.get("build_id"),
        "vcs_ref": build.get("vcs_ref"),
    }
    libs = output_libs()
    if root is not None:
        # A checkout's HEAD is authoritative even when build metadata exists:
        # the checkout can move to another commit under a long-lived process.
        head = git(root, "rev-parse", "HEAD")
        dirty, dirty_digest = dirty_state(root)
        identity["dirty"] = dirty
        identity["dirty_digest"] = dirty_digest if dirty else None
        if dirty and dirty_digest is None:
            identity["dirty"] = None  # dirty but unhashable: unknown, never clean
        if head:
            identity["vcs_ref"] = head.decode().strip()
        else:
            # HEAD unreadable (git missing, dubious ownership): keep the build's
            # ref as the best-known commit, but the identity is incomplete.
            identity["dirty"], identity["dirty_digest"] = None, None
    else:
        # No checkout: an image or wheel. An immutable build is clean by definition;
        # anything else is unknown.
        identity["dirty"] = False if build.get("build_id") else None
        identity["dirty_digest"] = None
    identity["libs"] = None if build.get("build_id") else libs
    # Always identity, even for an immutable build: one image runs on several platforms.
    identity["machine"] = machine()
    identity["system"] = system()
    return CodeIdentity(identity=identity, detail=detail_of(libs))
