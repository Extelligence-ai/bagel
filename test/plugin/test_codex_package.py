"""The OpenAI Plugins Directory package: shared skills plus a Codex-only overlay.

The overlay (packaging/codex/) carries the setup text the Claude directory
refuses inside plugin/, so the Codex zip can tell a new user how to connect
Bagel while plugin/ (what the Claude directory reads) stays unchanged.
"""

import hashlib
import json
import pathlib
import zipfile

import pytest

from scripts import package_codex_directory

PLUGIN = pathlib.Path("plugin")
OVERLAY = pathlib.Path("packaging/codex")
UVX_ADD = 'codex mcp add bagel -- uvx --from "bagel-mcp['
SHARED_FALLBACK = "say so and stop"


def _tree_digest(root: pathlib.Path) -> dict[str, str]:
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture(scope="module")
def package(tmp_path_factory: pytest.TempPathFactory) -> dict[str, bytes]:
    out = tmp_path_factory.mktemp("codex") / "bagel.zip"
    package_codex_directory.build(out)
    with zipfile.ZipFile(out) as archive:
        return {name: archive.read(name) for name in archive.namelist()}


def _manifest(package: dict[str, bytes]) -> dict:
    return json.loads(package[".codex-plugin/plugin.json"])


def _skills(package: dict[str, bytes]) -> dict[str, str]:
    return {
        name: data.decode()
        for name, data in package.items()
        if name.startswith("skills/") and name.endswith("/SKILL.md")
    }


def test_build_leaves_plugin_folder_byte_for_byte_unchanged(tmp_path: pathlib.Path) -> None:
    # plugin/ is the Claude directory package; the Codex build only reads it.
    before = _tree_digest(PLUGIN)
    package_codex_directory.build(tmp_path / "bagel.zip")
    assert _tree_digest(PLUGIN) == before


def test_codex_overlay_lives_outside_the_plugin_folder() -> None:
    assert (OVERLAY / "setup.md").is_file()
    for path in PLUGIN.rglob("*"):
        if path.is_file() and path.suffix in {".md", ".json"}:
            assert UVX_ADD not in path.read_text(), path


def test_every_codex_skill_carries_the_codex_setup_paragraph(package: dict[str, bytes]) -> None:
    skills = _skills(package)
    for skill in PLUGIN.joinpath("skills").iterdir():
        assert f"skills/{skill.name}/SKILL.md" in skills
    for name, text in skills.items():
        assert UVX_ADD in text, name
        assert "start a new" in text.lower(), name
        assert "startup_timeout_sec" in text, name
        assert "-v " in text, name  # Docker is spelled out with the data mount
        assert SHARED_FALLBACK not in text, name


def test_shared_skills_keep_their_claude_fallback() -> None:
    # The overlay replaces this sentence in the Codex zip; it must stay in plugin/.
    for name in ("triaging-robot-logs", "authoring-pipelines"):
        assert SHARED_FALLBACK in (PLUGIN / "skills" / name / "SKILL.md").read_text()


def test_default_prompts_work_for_any_user(package: dict[str, bytes]) -> None:
    prompts = _manifest(package)["interface"]["defaultPrompt"]
    # Directory rules: an array of up to three unique prompts, 128 chars each.
    assert isinstance(prompts, list) and 1 <= len(prompts) <= 3
    assert len(set(prompts)) == len(prompts)
    for prompt in prompts:
        assert len(prompt) <= 128, prompt
        # No path that only exists inside the Bagel repo or image.
        assert "data/sample" not in prompt, prompt


def test_listing_copy_is_true_for_a_skills_only_package(package: dict[str, bytes]) -> None:
    manifest = _manifest(package)
    copy = " ".join([manifest["description"], manifest["interface"]["longDescription"]]).lower()
    assert "mcp connection" not in copy
    assert "local install" in copy
    assert "codex" in copy
    assert len(manifest["interface"]["shortDescription"]) <= 30
    assert "mcpServers" not in manifest


def test_listing_version_follows_the_shared_plugin(package: dict[str, bytes]) -> None:
    shared = json.loads((PLUGIN / ".codex-plugin" / "plugin.json").read_text())
    assert _manifest(package)["version"] == shared["version"]


def test_onboarding_skill_is_packaged_and_declared(package: dict[str, bytes]) -> None:
    onboarding = _manifest(package)["extensions"]["com.openai"]["onboardingSkill"]
    assert onboarding.startswith("./skills/") and onboarding.endswith("/SKILL.md")
    text = package[onboarding.removeprefix("./")].decode()
    assert text.startswith("---\nname: ")
    assert "\ndescription: " in text.split("---", 2)[1]
    assert "describe_data_source" in text
    assert UVX_ADD in text
    assert "new session" in text.lower()


def test_codex_readme_is_the_codex_listing(package: dict[str, bytes]) -> None:
    readme = package["README.md"].decode()
    assert "/plugin install" not in readme  # the Claude Code install line
    assert UVX_ADD in readme
    for skill in _skills(package):
        assert skill.split("/")[1].replace("-", " ") in readme.lower(), skill


def test_codex_package_has_no_claude_files_or_mcp_config(package: dict[str, bytes]) -> None:
    assert not any(name.startswith(".claude-plugin/") for name in package)
    assert not any(name.endswith(".mcp.json") for name in package)


def test_manual_setup_fetches_bagel_before_the_first_session(package: dict[str, bytes]) -> None:
    # A cold uvx download takes longer than Codex's 10 s MCP startup timeout,
    # so every manual setup path pre-fetches Bagel before registering it.
    prefetch = 'uvx --from "bagel-mcp[ros,px4]" bagel-mcp --help && ' + UVX_ADD
    assert prefetch in package["README.md"].decode()
    assert prefetch in _manifest(package)["interface"]["longDescription"]


def test_extras_lists_cover_live_mqtt(package: dict[str, bytes]) -> None:
    # The listing promises live MQTT, which needs the `iot` extra.
    texts = {
        "setup.md": (OVERLAY / "setup.md").read_text(),
        "README.md": package["README.md"].decode(),
        "codex runbook": pathlib.Path("doc/runbooks/setup/codex.md").read_text(),
    }
    for name, text in texts.items():
        assert "`iot` for live MQTT" in text, name


def test_onboarding_fixes_a_missing_extra_with_uvx_not_pip(package: dict[str, bytes]) -> None:
    text = package["skills/getting-started/SKILL.md"].decode()
    first_answer = text.split("## 3. First answer", 1)[1].split("## If the bagel tools", 1)[0]
    assert "pip install" not in first_answer
    assert "codex mcp add" in first_answer
    assert "new session" in first_answer


def test_listing_names_mdf4_consistently(package: dict[str, bytes]) -> None:
    long_description = _manifest(package)["interface"]["longDescription"]
    assert "MF4" not in long_description.replace("MDF4", "")
    assert "MDF4" in long_description


def test_package_is_marked_desktop_only(package: dict[str, bytes]) -> None:
    # Bagel reads local files, so it cannot work in ChatGPT on the web or
    # mobile. OpenAI's desktop-only docs put this flag at the top level of a
    # legacy .codex-plugin/plugin.json.
    assert _manifest(package)["requires_local_executor"] is True


def test_listing_has_every_url_the_portal_reads_from_the_zip(package: dict[str, bytes]) -> None:
    # The portal refused 0.3.6 with "Support URL is required". It reads these
    # from the zip's `interface` object; they can't be typed into the form.
    interface = _manifest(package)["interface"]
    assert interface["supportURL"] == "https://github.com/Extelligence-ai/bagel/issues"
    for key in ("websiteURL", "supportURL", "privacyPolicyURL", "termsOfServiceURL"):
        assert interface.get(key, "").startswith("https://"), key


def test_listing_has_the_other_required_fields_and_icons(package: dict[str, bytes]) -> None:
    manifest = _manifest(package)
    interface = manifest["interface"]
    for key in ("name", "version", "description"):
        assert manifest.get(key), key
    assert manifest["author"]["name"]
    for key in ("displayName", "shortDescription", "longDescription", "developerName", "category"):
        assert interface.get(key), key
    assert len(interface["displayName"]) <= 30
    assert len(interface["longDescription"]) <= 4000
    assert isinstance(interface["capabilities"], list)
    for key in ("logo", "composerIcon"):
        assert interface[key].removeprefix("./") in package, key
