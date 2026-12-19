"""Settings for Bagel."""

import pathlib

from pydantic_settings import BaseSettings, SettingsConfigDict

BYTE = 1
KB = 1024 * BYTE
MB = 1024 * KB
GB = 1024 * MB


class Settings(BaseSettings):
    """Settings for Bagel."""

    model_config = SettingsConfigDict(
        case_sensitive=True,
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Directory name for Bagel artifacts
    ARTIFACT_DIRNAME: str = "artifacts"

    # Directory for Bagel artifacts
    ARTIFACT_DIRECTORY: str = str(pathlib.Path.home() / ".bagel" / ARTIFACT_DIRNAME)

    # Directory for caching intermediate artifacts
    CACHE_DIRECTORY: str = str(pathlib.Path.home() / ".cache" / "bagel")

    # Directory of user-authored capabilities (.poml or .md files) discovered by
    # list_agent_capabilities alongside the builtins and writable via the
    # save_agent_capability tool. Mounted from the host in compose.yaml so
    # capabilities survive container restarts. Missing directory = builtins only.
    USER_CAPABILITIES_DIRECTORY: str = str(pathlib.Path.home() / ".bagel" / "capabilities")

    # Directory saved pipelines are written to by save_pipeline (its default
    # target) and the ONLY directory list_pipelines / get_pipeline / delete_pipeline read
    # from and delete from. The single source of truth for "the trusted
    # pipelines root": those two tools accept no directory argument, so an
    # MCP caller cannot point deletion at an arbitrary path (review #224).
    PIPELINES_DIRECTORY: str = "pipelines"

    # YAML manifest of live subscriptions (and their standing pipelines) to
    # establish when the server starts, so they survive container restarts.
    # If unset or missing, no startup subscriptions are made.
    STARTUP_PIPELINES_FILE: str | None = None

    # Minimum number of records per batch in arrow files
    MIN_ARROW_RECORD_BATCH_SIZE_COUNT: int = 500

    # Bytes per record batch in arrow files. Not always respected
    ARROW_RECORD_BATCH_SIZE_BYTES: int = 1 * GB

    # Hard row-count ceiling per record batch. The byte target above is
    # measured in Arrow bytes, but rows accumulate as Python objects (10-20x
    # overhead) until a batch flushes; with small rows the byte target alone
    # resolves to millions of buffered rows and can OOM the server (#134).
    MAX_ARROW_RECORD_BATCH_SIZE_COUNT: int = 100_000

    # Most array elements a query_messages / read_loggings cell returns in full,
    # counted through nested lists (a LIST of LISTs shares one budget). Larger
    # cells (an image's uint8[] data, a point cloud) come back as a summary with
    # their element count, dtype and first few elements instead of being dumped.
    QUERY_MAX_ARRAY_ELEMENTS: int = 1024

    # Bytes per topic buffer in a topic sink. Always respected
    JSONL_BUFFER_SIZE_PER_TOPIC_BYTES: int = 1 * GB

    # Max total bytes of cached .arrow query results under
    # <CACHE_DIRECTORY>/data/source_id=*/ . When a new cache file is about to
    # be written and the total exceeds this, the oldest-by-access files are
    # deleted first (cache entries are derived data and rebuild on demand).
    # 0 disables eviction. Live sink buffers, repos, and ARTIFACT_DIRECTORY
    # are never touched by eviction.
    CACHE_MAX_BYTES: int = 20 * GB

    # Max total nominal buffer bytes across all subscribed topics of one live
    # sink. 0 = unbounded (the historical behavior). When set, subscribe()
    # refuses new topics that would exceed it with BufferCapacityExceededError
    # instead of silently growing; note on-disk usage can transiently reach 2x
    # nominal because a rotated overflow file is retained until the next
    # rotation.
    SINK_TOTAL_BUFFER_BYTES: int = 0

    # Live pipelines run on a worker thread, off the ingest thread (bagel_mcp/sink/worker.py).
    # Fires waiting beyond either bound are dropped and counted in the run summary.
    # The topic buffer must hold a pipeline's lookback plus MAX_LAG_SECONDS of data.
    LIVE_PIPELINE_MAX_PENDING: int = 100
    LIVE_PIPELINE_MAX_LAG_SECONDS: float = 120.0
    # How long closing a sink waits for queued fires to finish.
    LIVE_PIPELINE_DRAIN_SECONDS: float = 60.0

    # Number of messages to buffer in rosbridge before sending over the WebSocket
    ROSBRIDGE_QUEUE_LENGTH: int = 1000

    # Column name for timestamps in arrow files, i.e., when messages were recorded
    TIMESTAMP_SECONDS_COLUMN_NAME: str = "timestamp_seconds"

    # Whether to use cloudini for pointcloud compression/decompression by default
    CLOUDINI_ENABLED: bool = True

    # Fleet streaming (beta). True (the default) lets an enrolled robot send
    # streams, events, captures and status to its configured fleet broker and
    # control endpoint. False makes the fleet publish subsystem (streaming,
    # capture delivery, application control) inert regardless of other fleet
    # settings: it opens no fleet connection and publishes nothing. It does not
    # switch off Bagel's other outbound features (bucket uploads, notifications,
    # hosted decision backends).
    FLEET_ENABLED: bool = True

    # Local operator settings; an empty sources path disables capture delivery.
    FLEET_DELIVERY_SOURCES: str | None = None
    FLEET_DELIVERY_DIRECTORY: str = str(pathlib.Path.home() / ".bagel" / "delivery")
    FLEET_CONTROL_URL: str | None = None
    # Where capture-ownership stamps live. Unset keeps the historical location
    # beside FLEET_DELIVERY_DIRECTORY; a worker whose delivery directory is not a
    # persistent volume (the application worker) must point this at its state volume.
    CAPTURE_OWNERSHIP_DIRECTORY: str | None = None

    # Disk budget for the fleet spool's channels lane (store-and-forward
    # outbox under CACHE_DIRECTORY/publish/). Oldest segments are dropped
    # first when over budget; events and heartbeats are never dropped and
    # don't count against this cap. Transient overshoot of one segment
    # (~4 MB) is possible while rotating.
    FLEET_SPOOL_MAX_BYTES: int = 268_435_456

    # Disk budget for the fleet event-artifact store (MCAP windows written on
    # events, under CACHE_DIRECTORY/publish-artifacts/). Deliberately outside
    # the spool root -- Spool.stats() lane-scans its root's subdirectories, and
    # an artifact directory there would be misread as a lane. Oldest files are
    # dropped first when over budget.
    FLEET_ARTIFACTS_MAX_BYTES: int = 268_435_456

    # Max samples held in the router's bounded queue between the buffer tap
    # and the router thread. On overflow the oldest sample is dropped to make
    # room for the newest; the queue never blocks the tap.
    FLEET_QUEUE_MAX_SAMPLES: int = 10_000

    # Suppression cap for the fleet event engine: at most this many firings
    # per rule in any trailing 60s window; the rest are counted and reported
    # as `suppressed` on the next firing that passes the gate. See
    # bagel_mcp/sink/publish/events.py.
    FLEET_EVENTS_MAX_PER_MINUTE: int = 6

    # Per-topic ring buffer sample cap for the fleet event engine (rules
    # sharing a topic share one ring). Oldest samples are dropped first when
    # over budget. See bagel_mcp/sink/publish/events.py.
    FLEET_EVENT_RING_MAX_SAMPLES: int = 10_000

    # Per-topic ring buffer byte budget for the fleet event engine, using an
    # approximate (json.dumps-based) per-sample size. Oldest samples are
    # dropped first when over budget. See bagel_mcp/sink/publish/events.py.
    FLEET_EVENT_RING_MAX_BYTES: int = 67_108_864

    # Directory holding this robot's fleet enrollment identity: robot.key
    # (mode 0600), robot.crt, ca.crt, identity.yaml (tenant, robot_id,
    # broker_url, enroll_url, expires_at). See bagel_mcp/sink/publish/identity.py.
    FLEET_IDENTITY_DIRECTORY: str = str(pathlib.Path.home() / ".bagel" / "identity")

    # Browser pairing (/fleet/connect) is opt-in. Publish the MCP port on
    # loopback only; requests from any other Host are refused.
    FLEET_PAIRING_UI_ENABLED: bool = False

    # Device-code pairing worker (pair from your own computer by entering a
    # code shown by the robot). Off by default; when on, it uses
    # FLEET_ENROLL_URL and the identity directory above.
    FLEET_PAIRING_DEVICE_ENABLED: bool = False

    # Dev-only escape hatch: allows an unencrypted mqtt:// fleet broker when
    # the host resolves to loopback or a private (RFC1918/RFC4193) address.
    # False in production -- mqtts:// with an enrolled identity is the only
    # transport allowed. See bagel_mcp/sink/publish/connect.py.
    FLEET_DEV_INSECURE: bool = False

    # One-time enrollment token for first-boot fleet enrollment. Consumed at
    # first boot (POSTed to FLEET_ENROLL_URL to obtain identity; once
    # identity.yaml exists this and FLEET_ENROLL_URL are no longer needed)
    # and never persisted -- it never reaches disk or a log line.
    FLEET_ENROLL_TOKEN: str | None = None

    # Enrollment server base URL used for first-boot enrollment (paired with
    # FLEET_ENROLL_TOKEN) and identity renewal. See bagel_mcp/sink/publish/identity.py.
    FLEET_ENROLL_URL: str | None = None

    # How often the fleet health report (bagel_mcp/sink/publish/health.py) is built
    # and published. 6 hours by default -- health is a slow-moving summary,
    # not a liveness signal (that's the heartbeat's job).
    FLEET_HEALTH_INTERVAL_S: float = 21_600.0

    # Grace period after startup before the first health report is built, so
    # transient boot-time conditions (still connecting, still enrolling)
    # don't get reported as failures before the runtime has had a chance to
    # settle.
    FLEET_HEALTH_SETTLE_S: float = 60.0

    # Default quantization resolution in meters for cloudini lossy compression
    CLOUDINI_DEFAULT_RESOLUTION: float = 0.001
    ###############################################
    # S3 configuration for uploading artifacts to #
    # the Extelligence platform.                  #
    ###############################################

    EXTELLIGENCE_S3_BUCKET_NAME: str | None = None  # If not set, artifact upload is disabled

    EXTELLIGENCE_S3_BUCKET_REGION: str | None = None  # If not set, will use default region

    ################################################
    # The following settings default to the values #
    # in the repo's ".env", which Compose also     #
    # interpolates from. Images ship no .env: the  #
    # defaults below are the source of truth for a #
    # running container (#158).                    #
    ################################################

    # Whether running in a container
    CONTAINER_MODE: bool = False

    # Host of the MCP server. Defaults to loopback so a bare `uv run
    # python -m bagel_mcp.server` outside Compose never exposes the unauthenticated endpoint
    # on all interfaces. Containers NEED 0.0.0.0 for Docker port publishing;
    # compose.yaml injects MCP_SERVER_HOST=0.0.0.0 explicitly per service.
    MCP_SERVER_HOST: str = "127.0.0.1"

    # Port of the MCP server
    MCP_SERVER_PORT: int = 8000

    # Which library reads and writes ROS bag files (bagel_mcp.bags): "auto" picks the
    # pure-Python rosbags library when it is installed (the `ros` extra; every service
    # image has it) and otherwise the native ROS stack of a service image; "rosbags"
    # or "native" pins one. The parity tests run both over the same fixtures.
    BAG_BACKEND: str = "auto"

    # MCP transport: "both" (default) serves legacy SSE at /sse and streamable
    # HTTP at /mcp on one port, so SSE-configured clients and streamable-only
    # clients (Codex's native MCP client) connect without configuration (#168).
    # Set "sse" or "streamable-http" to pin a single transport.
    MCP_TRANSPORT: str = "both"

    # Fleet build provenance: unique identifier for this build (image layer, CI run ID, etc.).
    # When set, stamped into heartbeat and event payloads under a "build" key.
    # Images may bake this in at build time; otherwise sourced from environment at runtime.
    BAGEL_BUILD_ID: str | None = None

    # Fleet build provenance: version control reference (tag, branch, commit hash, etc.).
    # Optional; only included in provenance when BAGEL_BUILD_ID is also set.
    # Images may bake this in at build time; otherwise sourced from environment at runtime.
    BAGEL_VCS_REF: str | None = None


settings = Settings()

pathlib.Path(settings.CACHE_DIRECTORY).mkdir(parents=True, exist_ok=True)
