"""Write the navigation cheat sheet capability from the plugin reference page.

The page is the source; the capability is a generated copy so the two cannot drift.
Run ``python scripts/build_nav_cheatsheet_poml.py`` after editing the page;
``test/agent/test_nav_cheatsheet.py`` fails if the copy is stale.
"""

import html
import pathlib

ROOT = pathlib.Path(__file__).resolve().parent.parent
SOURCE = ROOT / "plugin/references/navigation.md"
TARGET = ROOT / "bagel_mcp/agent/triage/navigation.poml"


def render() -> str:
    """Return the capability file text for the current page."""
    body = html.escape(SOURCE.read_text(encoding="utf-8"), quote=False)
    return f"<poml>\n<task>\n{body}</task>\n</poml>\n"


if __name__ == "__main__":
    TARGET.write_text(render(), encoding="utf-8")
