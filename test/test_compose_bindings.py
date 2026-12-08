"""Published ports must bind to localhost only (issue #158).

Docker publishes to 0.0.0.0 when the host side has no IP prefix, which exposes
the unauthenticated MCP endpoint (and Jupyter) to the whole LAN and bypasses
host firewalls like ufw. SECURITY.md's stated posture is localhost/trusted
network, so the compose file must match it by default.
"""

import pathlib
import re

import yaml

# Matches COPY of the local .env itself; deliberately does NOT match
# .env.example or other .env-prefixed sample files (Copilot on #163).
COPY_ENV_PATTERN = re.compile(r"\s*COPY\b.*[\s/]\.env(?=\s|$)")


def _services() -> dict:
    compose = yaml.safe_load(pathlib.Path("compose.yaml").read_text(encoding="utf-8"))
    return compose["services"]


def test_every_published_port_binds_to_localhost() -> None:
    offenders = []
    for name, service in _services().items():
        for mapping in service.get("ports", []):
            if not str(mapping).startswith("127.0.0.1:"):
                offenders.append(f"{name}: {mapping}")
    assert not offenders, f"ports published to all interfaces: {offenders}"


def test_container_side_host_still_binds_all_interfaces() -> None:
    """Every MCP-publishing service must inject MCP_SERVER_HOST=0.0.0.0.

    The settings default is loopback (secure for bare host runs, Codex on
    #160), so containers must opt into all-interfaces explicitly or Docker
    port publishing cannot reach them.
    """
    offenders = []
    for name, service in _services().items():
        env = service.get("environment", {}) or {}
        if "MCP_SERVER_PORT" not in env:
            continue
        if str(env.get("MCP_SERVER_HOST", "")) != "0.0.0.0":  # noqa: S104 -- asserting config, not binding
            offenders.append(name)
    assert not offenders, f"services missing MCP_SERVER_HOST=0.0.0.0: {offenders}"


def test_host_run_defaults_to_loopback() -> None:
    """Bare host runs must not expose the unauthenticated endpoint."""
    env = pathlib.Path(".env").read_text(encoding="utf-8")
    assert "MCP_SERVER_HOST=127.0.0.1" in env


def test_every_mcp_publishing_service_passes_mcp_server_port_env() -> None:
    """Services that publish the MCP port must also inject MCP_SERVER_PORT.

    Settings defaults MCP_SERVER_PORT to 8000 (issue #158's Task 2), so a user
    who edits the port in .env but relies only on compose's `ports:` mapping
    gets a host-side mapping to their custom port while the in-container
    server keeps listening on 8000 -- connection refused. Every service whose
    `ports:` block maps `${MCP_SERVER_PORT}:${MCP_SERVER_PORT}` must also pass
    MCP_SERVER_PORT through its `environment:` block so the in-container
    server picks up the same value.
    """
    offenders = []
    for name, service in _services().items():
        mappings = [str(m) for m in service.get("ports", [])]
        publishes_mcp_port = any("${MCP_SERVER_PORT}" in m for m in mappings)
        if not publishes_mcp_port:
            continue
        env = service.get("environment", {}) or {}
        if str(env.get("MCP_SERVER_PORT", "")) != "${MCP_SERVER_PORT}":
            offenders.append(name)
    assert not offenders, (
        f"services publish the MCP port but don't pass MCP_SERVER_PORT in environment: {offenders}"
    )


def test_every_fleet_enabled_service_forwards_enrollment_settings() -> None:
    """Every service that gets FLEET_ENABLED must also get the enrollment settings.

    Codex review (round 2): compose.yaml forwarded FLEET_ENABLED but not
    FLEET_ENROLL_TOKEN/FLEET_ENROLL_URL, so `maybe_enroll_on_first_boot()`
    silently no-ops even when an operator exports both on the host --
    production mqtts:// startup fails with no obvious cause. Also requires
    FLEET_DEV_INSECURE passthrough, matching FLEET_ENABLED's own
    ``${VAR:-default}`` style.

    FLEET_IDENTITY_DIRECTORY is deliberately excluded (Codex round 3): the
    volume mount already fixes the container-side path, and forwarding a
    host-set override would let the container write identity material
    off-volume where it's lost on recreation. See
    test_fleet_identity_directory_is_not_forwarded below.
    """
    required = {
        "FLEET_ENROLL_TOKEN": "${FLEET_ENROLL_TOKEN:-}",
        "FLEET_ENROLL_URL": "${FLEET_ENROLL_URL:-}",
        "FLEET_DEV_INSECURE": "${FLEET_DEV_INSECURE:-false}",
    }
    offenders = []
    for name, service in _services().items():
        env = service.get("environment", {}) or {}
        if "FLEET_ENABLED" not in env:
            continue
        for key, expected in required.items():
            if str(env.get(key, "")) != expected:
                offenders.append(f"{name}: {key}")
    assert not offenders, f"FLEET_ENABLED services missing enrollment passthrough: {offenders}"


def test_fleet_identity_directory_is_not_forwarded() -> None:
    """FLEET_IDENTITY_DIRECTORY must never be forwarded into the container.

    Codex review (round 3): forwarding this var let an operator override the
    in-container identity path independently of the bind mount below,
    silently steering enrollment writes off the persisted volume where a
    container recreation would lose them. The bind mount is the only thing
    that defines the container-side identity path now.
    """
    offenders = []
    for name, service in _services().items():
        env = service.get("environment", {}) or {}
        if "FLEET_ENABLED" not in env:
            continue
        if "FLEET_IDENTITY_DIRECTORY" in env:
            offenders.append(name)
    assert not offenders, f"must not forward FLEET_IDENTITY_DIRECTORY: {offenders}"


def test_every_fleet_enabled_service_persists_identity_directory() -> None:
    """The identity directory must be mounted from the host, not left in the container layer.

    Codex review (round 2): with the documented `docker compose run`
    workflow, an unmounted identity directory lives only in the one-off
    container's writable layer and is lost on exit; because
    FLEET_ENROLL_TOKEN is single-use, a later run can't re-enroll to replace
    it. The bind mount's container-side path (/home/ubuntu/.bagel/identity)
    is now the sole definition of where identity material lives -- see
    test_fleet_identity_directory_is_not_forwarded (Codex round 3).
    """
    expected = "${HOME}/.bagel/identity:/home/ubuntu/.bagel/identity"
    offenders = []
    for name, service in _services().items():
        env = service.get("environment", {}) or {}
        if "FLEET_ENABLED" not in env:
            continue
        volumes = [str(v) for v in service.get("volumes", [])]
        if expected not in volumes:
            offenders.append(name)
    assert not offenders, f"FLEET_ENABLED services missing a persistent identity mount: {offenders}"


def test_no_dockerfile_copies_env_file() -> None:
    """Published images must never bake in the local .env (see SECURITY.md).

    Task 2 (#158) removed the `COPY .env` that used to embed local secrets
    into public image layers. This guards against it silently coming back in
    a future Dockerfile edit or a new Dockerfile.*.
    """
    offenders = []
    for dockerfile in sorted(pathlib.Path("docker").glob("Dockerfile.*")):
        for lineno, line in enumerate(dockerfile.read_text(encoding="utf-8").splitlines(), start=1):
            if COPY_ENV_PATTERN.match(line):
                offenders.append(f"{dockerfile}:{lineno}: {line.strip()}")
    assert not offenders, f"Dockerfile(s) copy .env into the image: {offenders}"


def test_fleet_settings_only_on_services_whose_image_installs_the_fleet_extra() -> None:
    """PR #326 review: services built without a BAGEL_FLEET build arg never
    install the fleet extra, so compose must not switch fleet on, forward
    enrollment settings, or bind-mount (and on Linux, root-create) the
    identity directory for them."""
    offenders = []
    for name, service in _services().items():
        build = service.get("build")
        args = (build.get("args") or {}) if isinstance(build, dict) else {}
        if "BAGEL_FLEET" in args:
            continue
        env = service.get("environment", {}) or {}
        fleet_env = sorted(key for key in env if key.startswith("FLEET_"))
        identity_mounts = [v for v in service.get("volumes", []) if ".bagel/identity" in str(v)]
        if fleet_env or identity_mounts:
            offenders.append(f"{name}: {fleet_env} {identity_mounts}")
    assert not offenders, f"fleet settings on images without the fleet extra: {offenders}"


def test_fleet_state_is_explicitly_opt_in() -> None:
    overlay = yaml.safe_load(pathlib.Path("compose.fleet.yaml").read_text())["services"]
    targets = {
        "/home/ubuntu/.cache/bagel/publish",
        "/home/ubuntu/.cache/bagel/publish-artifacts",
        "/home/ubuntu/.bagel/delivery",
        "/home/ubuntu/.bagel/capture-ownership",
    }
    assert "ros2-kilted" in overlay
    for name, service in _services().items():
        mounts = service.get("volumes", [])
        defaults = {m["target"] if isinstance(m, dict) else str(m).split(":", 1)[1] for m in mounts}
        assert not targets & defaults
        if any(str(m).endswith(":/home/ubuntu/.bagel/identity") for m in mounts):
            opted_in = overlay[name]["volumes"]
            assert {m["target"] for m in opted_in} == targets
            assert all(
                m["type"] == "bind" and m["bind"]["create_host_path"] is False for m in opted_in
            )


def test_delivery_overlay_matches_fleet_overlay_and_never_creates_host_paths() -> None:
    """compose.fleet-delivery.yaml layers on compose.fleet.yaml (#361 review)."""
    fleet = yaml.safe_load(pathlib.Path("compose.fleet.yaml").read_text())["services"]
    delivery = yaml.safe_load(pathlib.Path("compose.fleet-delivery.yaml").read_text())["services"]
    assert set(delivery) == set(fleet)
    for service in delivery.values():
        assert all(
            isinstance(m, dict) and m["type"] == "bind" and m["bind"]["create_host_path"] is False
            for m in service["volumes"]
        )
