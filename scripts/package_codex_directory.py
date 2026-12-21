"""Build the skills-only plugin ZIP for the OpenAI Plugins Directory.

The directory only accepts MCP servers on a public HTTPS origin, and Bagel's
server runs on the user's machine. So the directory package ships the skills
without an MCP connection, and tells the user how to connect Bagel instead.

`plugin/` is what the Claude plugin directory reads, and that directory refuses
plugin text that tells the user to install or connect a server. So the
Codex-only parts live in `packaging/codex/` and are applied here, at build
time, without touching `plugin/`:

- `manifest.json` is merged into the Codex manifest (listing copy, starter
  prompts, onboarding skill, and the desktop-only flag `requires_local_executor`).
- `setup.md` replaces each skill's "say so and stop" fallback with the Codex
  setup steps.
- `README.md` replaces the Claude-oriented listing README.
- `skills/` adds Codex-only skills (getting started).
"""

import argparse
import json
import sys
import zipfile
from pathlib import Path

PLUGIN = Path("plugin")
OVERLAY = Path("packaging/codex")
EXCLUDED = {".claude-plugin", ".cursor-plugin", ".DS_Store"}
SHARED_FALLBACK = "If the bagel tools aren't available in this session, say so and stop.\n"


def _merge(base: dict, override: dict) -> dict:
    """Return `base` with `override` merged in; nested objects merge key by key."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def directory_manifest() -> dict:
    """Return the Codex manifest with the overlay applied and no MCP connection."""
    manifest = json.loads((PLUGIN / ".codex-plugin" / "plugin.json").read_text())
    manifest.pop("mcpServers", None)
    return _merge(manifest, json.loads((OVERLAY / "manifest.json").read_text()))


def codex_skill(text: str) -> str:
    """Swap the shared fallback for the Codex setup steps, appended at the end."""
    body = text.replace(SHARED_FALLBACK, "").rstrip("\n")
    return f"{body}\n\n{(OVERLAY / 'setup.md').read_text()}"


def package_files() -> dict[str, Path]:
    """Every file in the directory package, by archive name."""
    files = {
        path.relative_to(PLUGIN).as_posix(): path
        for path in PLUGIN.rglob("*")
        if path.is_file() and not EXCLUDED.intersection(path.relative_to(PLUGIN).parts)
    }
    files["README.md"] = OVERLAY / "README.md"
    for path in (OVERLAY / "skills").rglob("*"):
        if path.is_file():
            files[path.relative_to(OVERLAY).as_posix()] = path
    return dict(sorted(files.items()))


def build(out: Path) -> None:
    """Write the directory ZIP, rooted at the plugin directory."""
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, path in package_files().items():
            if name == ".codex-plugin/plugin.json":
                archive.writestr(name, json.dumps(directory_manifest(), indent=2) + "\n")
            elif name.startswith("skills/") and name.endswith("/SKILL.md"):
                archive.writestr(name, codex_skill(path.read_text()))
            else:
                archive.write(path, name)


def main() -> None:
    """Build the package; the version goes in the default file name."""
    version = directory_manifest()["version"]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=Path(f"bagel-plugin-{version}.zip"))
    args = parser.parse_args()
    build(args.out)
    sys.stdout.write(f"{args.out}\n")


if __name__ == "__main__":
    main()
