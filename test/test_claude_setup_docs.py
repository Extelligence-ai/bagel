"""Claude setup guidance must lead a new user to working Bagel tools.

The Claude plugin ships skills only (the Claude directory refuses local MCP
servers from unverified organizations), so a plugin user's first working
answer depends on these docs, which live outside `plugin/`:

- the uvx command must carry the `ros` extra: a bare `uvx bagel-mcp` cannot
  read `.db3` or ROS 1 `.bag` files;
- a first, cold `uvx` launch downloads about a gigabyte of packages and
  outlasts Claude Code's 30-second MCP connect timeout, so the docs must say
  to warm the cache first;
- the root README's Claude plugin section must point to that setup, or the
  skills' "tools aren't available" stop is a dead end.
"""

import pathlib
import re

README = pathlib.Path("README.md")
CLAUDE_CODE = pathlib.Path("doc/runbooks/setup/claude_code.md")
CLAUDE_DESKTOP = pathlib.Path("doc/runbooks/setup/claude_desktop.md")

WARM = 'uvx --from "bagel-mcp[ros]" bagel-mcp --help'


def _uvx_commands(text: str) -> list[str]:
    """Every shell or JSON line that launches bagel-mcp through uvx."""
    lines = text.splitlines()
    return [line for line in lines if re.search(r"\buvx\b", line) and "bagel-mcp" in line]


def _readme_section(heading_fragment: str) -> str:
    text = README.read_text()
    start = text.index(heading_fragment)
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else None]


def test_claude_code_runbook_uvx_commands_carry_the_ros_extra() -> None:
    commands = _uvx_commands(CLAUDE_CODE.read_text())
    assert commands, "the Claude Code runbook must give the uvx setup"
    for line in commands:
        assert "bagel-mcp[ros" in line, line


def test_claude_code_runbook_warms_the_uvx_cache_first() -> None:
    text = CLAUDE_CODE.read_text()
    assert WARM in text
    assert text.index(WARM) < text.index("claude mcp add bagel --")


def test_claude_desktop_runbook_exists_and_uses_the_ros_extra() -> None:
    text = CLAUDE_DESKTOP.read_text()
    assert "claude_desktop_config.json" in text
    assert WARM in text
    for line in _uvx_commands(text):
        assert "bagel-mcp[ros" in line, line


def test_readme_links_every_claude_runbook() -> None:
    text = README.read_text()
    assert "doc/runbooks/setup/claude_code.md" in text
    assert "doc/runbooks/setup/claude_desktop.md" in text


def test_readme_claude_plugin_section_points_to_server_setup() -> None:
    section = _readme_section("## 🔌 Agent plugins")
    # The Claude paragraphs come before the first paragraph that starts with "Codex".
    claude_part = section[: re.search(r"\nCodex", section).start()]
    assert "doc/runbooks/setup/claude_code.md" in claude_part


def test_readme_install_warns_about_the_cold_first_launch() -> None:
    section = _readme_section("## 📦 Install")
    assert WARM in section


PLUGIN_INSTALL = "/plugin marketplace add Extelligence-ai/bagel\n/plugin install bagel@bagel\n"


def test_plugin_install_steps_match_in_readme_and_runbook() -> None:
    # The two-step form works on every Claude Code version; the one-step
    # `--marketplace` flag needs v2.1.275 or later in a session.
    assert PLUGIN_INSTALL in README.read_text()
    assert PLUGIN_INSTALL in CLAUDE_CODE.read_text()
