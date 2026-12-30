"""Structural tests for the shared agent plugin manifests."""

import json
import pathlib
import re
import zipfile

from scripts import package_codex_directory


def test_plugin_manifest_is_valid_json_with_required_fields() -> None:
    manifest = json.loads(pathlib.Path("plugin/.claude-plugin/plugin.json").read_text())
    assert manifest["name"] == "bagel"
    assert manifest["description"]
    assert manifest["version"]


def test_marketplace_lists_the_plugin() -> None:
    marketplace = json.loads(pathlib.Path(".claude-plugin/marketplace.json").read_text())
    sources = json.dumps(marketplace)
    assert "bagel" in sources
    assert "./plugin" in sources


def test_codex_manifest_mirrors_the_claude_plugin() -> None:
    codex = json.loads(pathlib.Path("plugin/.codex-plugin/plugin.json").read_text())
    claude = json.loads(pathlib.Path("plugin/.claude-plugin/plugin.json").read_text())
    assert codex["name"] == claude["name"] == "bagel"
    assert codex["version"] == claude["version"]
    assert codex["skills"] == "./skills/"
    # Manifest paths must resolve relative to the plugin root.
    assert (pathlib.Path("plugin") / codex["skills"]).resolve().is_dir()


def test_codex_manifest_has_directory_metadata() -> None:
    codex = json.loads(pathlib.Path("plugin/.codex-plugin/plugin.json").read_text())
    assert isinstance(codex["author"], dict) and codex["author"]["name"]
    assert isinstance(codex["interface"]["capabilities"], list)
    assert codex["interface"]["capabilities"]


def test_codex_sideload_marketplace_entry_is_codex_shaped() -> None:
    marketplace = json.loads(pathlib.Path(".agents/plugins/marketplace.json").read_text())
    (entry,) = marketplace["plugins"]
    assert entry["name"] == "bagel"
    assert entry["source"] == {"source": "local", "path": "./plugin"}
    assert entry["policy"]["installation"] in {"INSTALLED_BY_DEFAULT", "AVAILABLE", "NOT_AVAILABLE"}
    assert entry["policy"]["authentication"] in {"ON_INSTALL", "ON_USE"}
    assert entry["category"]


def test_cursor_marketplace_resolves_shared_plugin_and_components() -> None:
    marketplace = json.loads(pathlib.Path(".cursor-plugin/marketplace.json").read_text())
    (entry,) = marketplace["plugins"]
    plugin_root = pathlib.Path(entry["source"])
    assert plugin_root.resolve() == pathlib.Path("plugin").resolve()
    manifest = json.loads((plugin_root / ".cursor-plugin/plugin.json").read_text())
    assert entry["name"] == manifest["name"] == "bagel"
    skills = plugin_root / manifest["skills"]
    assert skills.resolve() == pathlib.Path("plugin/skills").resolve()
    assert {p.parent.name for p in skills.glob("*/SKILL.md")} == {
        "authoring-pipelines",
        "exporting-visualizations",
        "operating-fleet-streams",
        "operating-live-sinks",
        "triaging-robot-logs",
    }


def test_cursor_directory_metadata_and_paths_match_shared_plugin() -> None:
    # The directory importer reads the root plugin manifest before the marketplace.
    # It discovers nested components through plugin/.cursor-plugin/plugin.json.
    root_manifest = json.loads(pathlib.Path(".cursor-plugin/plugin.json").read_text())
    nested = json.loads(pathlib.Path("plugin/.cursor-plugin/plugin.json").read_text())
    claude = json.loads(pathlib.Path("plugin/.claude-plugin/plugin.json").read_text())
    for key in (
        "name",
        "description",
        "version",
        "author",
        "homepage",
        "repository",
        "license",
        "keywords",
    ):
        assert root_manifest[key] == nested[key]
    for key in ("name", "description", "version"):
        assert root_manifest[key] == claude[key]
    root_path = pathlib.Path(root_manifest["skills"])
    nested_path = pathlib.Path("plugin") / nested["skills"]
    assert root_path.exists()
    assert root_path.resolve() == nested_path.resolve()


def test_directory_package_ships_skills_without_local_mcp(tmp_path: pathlib.Path) -> None:
    # The OpenAI Plugins Directory rejects localhost MCP servers.
    out = tmp_path / "bagel.zip"
    package_codex_directory.build(out)
    with zipfile.ZipFile(out) as archive:
        names = set(archive.namelist())
        manifest = json.loads(archive.read(".codex-plugin/plugin.json"))
    assert not any(name.startswith(".claude-plugin/") for name in names)
    assert "mcpServers" not in manifest
    skills = {f"skills/{skill.name}/SKILL.md" for skill in pathlib.Path("plugin/skills").iterdir()}
    assert skills <= names


def test_plugin_ships_no_mcp_server_config() -> None:
    # The Claude plugin directory refuses servers that run on the user's
    # machine, and MCP config files anywhere in the plugin folder, from
    # unverified organizations. So every manifest ships skills only.
    for manifest_path in (
        "plugin/.claude-plugin/plugin.json",
        "plugin/.codex-plugin/plugin.json",
        "plugin/.cursor-plugin/plugin.json",
        ".cursor-plugin/plugin.json",
    ):
        manifest = json.loads(pathlib.Path(manifest_path).read_text())
        assert "mcpServers" not in manifest, manifest_path
    plugin_json = {p.name for p in pathlib.Path("plugin").rglob("*.json")}
    assert plugin_json == {"plugin.json"}


def test_all_manifests_share_one_version() -> None:
    versions = {
        json.loads(pathlib.Path(p).read_text())["version"]
        for p in (
            "plugin/.claude-plugin/plugin.json",
            "plugin/.codex-plugin/plugin.json",
            "plugin/.cursor-plugin/plugin.json",
            ".cursor-plugin/plugin.json",
        )
    }
    assert len(versions) == 1


def test_plugin_text_has_no_server_setup_steps() -> None:
    # The Claude plugin directory refuses plugin text that tells Claude or the
    # user to add an MCP server the plugin does not declare, so nothing in
    # plugin/ says how to run, install or connect the server. Setup lives in
    # the repo docs outside plugin/.
    for path in pathlib.Path("plugin").rglob("*"):
        if path.suffix not in {".md", ".json"}:
            continue
        text = path.read_text().lower()
        for pattern in (
            r"mcp add",
            r"--transport",
            r"localhost",
            r"\b8000\b",
            r"\buvx\b",
            r"pip install",
            r"\bdocker\b",
            r"\bcompose\b",
            r"on your machine",
        ):
            assert not re.search(pattern, text), (path, pattern)


def test_plugin_text_does_not_claim_data_never_leaves() -> None:
    # Bagel has outbound features (bucket uploads, notifications, hosted
    # decision backends), so the listing must not claim local-only.
    for path in pathlib.Path("plugin").rglob("*"):
        if path.suffix not in {".md", ".json"}:
            continue
        text = path.read_text().lower()
        for claim in ("never leaves", "nothing leaves", "entirely local", "fully local"):
            assert claim not in text, (path, claim)


def test_claude_manifest_declares_license() -> None:
    # The directory lists a plugin only with a LICENSE in the plugin folder or a
    # `license` field, and it reads only the plugin folder.
    manifest = json.loads(pathlib.Path("plugin/.claude-plugin/plugin.json").read_text())
    assert manifest["license"] == "Apache-2.0"


def test_plugin_folder_has_a_listing_readme_with_example_prompts() -> None:
    # The directory shows the plugin folder's README as the listing (at least
    # 40 words outside code blocks), and its policy asks for three working
    # example prompts.
    text = pathlib.Path("plugin/README.md").read_text()
    prose = re.sub(r"```.*?```", "", text, flags=re.S)
    assert len(prose.split()) >= 40
    examples = text.split("## Example prompts", 1)[1].split("\n## ", 1)[0]
    prompts = re.findall(r"^\d+\. \"", examples, re.M)
    assert len(prompts) >= 3


def test_plugin_readme_names_every_skill() -> None:
    # The listing must describe what the plugin ships, no more and no less.
    text = pathlib.Path("plugin/README.md").read_text().lower()
    for skill in pathlib.Path("plugin/skills").iterdir():
        assert skill.name.replace("-", " ") in text, skill.name


def test_plugin_text_does_not_say_it_needs_the_server() -> None:
    # The directory refused 0.3.3 because plugin text said the skills or
    # plugin need the Bagel MCP server or tools, which reads as telling the
    # user to add a server the plugin does not declare.
    for path in pathlib.Path("plugin").rglob("*"):
        if path.suffix not in {".md", ".json"}:
            continue
        text = path.read_text().lower()
        assert not re.search(r"needs? (the )?bagel", text), path
        assert "already available in the session" not in text, path
