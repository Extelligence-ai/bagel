"""Base classes and utilities for defining and running data processing pipelines."""

import abc
import copy
import logging
import pathlib
from collections.abc import Iterator, Mapping
from enum import Enum
from types import MappingProxyType, ModuleType
from typing import Any, ClassVar

import boto3
import botocore
import duckdb
from pydantic import BaseModel, ConfigDict, Field, field_validator

from bagel_mcp import artifacts, query
from bagel_mcp.di import module
from bagel_mcp.pipeline import progress, windows
from bagel_mcp.pipeline.results import RunSummary
from bagel_mcp.settings import settings
from bagel_mcp.source.context import SourceContext

SECOND = 1
MINUTE = 60 * SECOND
HOUR = 60 * MINUTE


_DISK_CAPTURE_OWNER = object()


def _capture_owner(override: object = _DISK_CAPTURE_OWNER) -> tuple[ModuleType | None, dict | None]:
    if not settings.FLEET_ENABLED:
        return None, None
    metadata = None
    try:
        from bagel_mcp.sink.publish import capture_metadata

        metadata = capture_metadata
        if override is _DISK_CAPTURE_OWNER:
            return metadata, metadata.current_owner()
        # Explicit unknown managed ownership must never fall back to disk enrollment.
        owner = dict(override) if isinstance(override, dict) else None
        if owner is not None and not all(
            owner.get(k) for k in ("tenant_id", "robot_id", "installation_id")
        ):
            owner = None
        return metadata, owner
    except Exception:
        logging.warning("Capture owner unavailable; fleet upload stays quarantined.")
        return metadata, None


def _stamp_capture_outputs(
    metadata: ModuleType | None, paths: list[pathlib.Path], owner: dict | None
) -> None:
    if metadata is not None:
        try:
            metadata.stamp_outputs(paths, owner)
        except Exception:
            logging.warning("Capture stamp unavailable; outputs retained locally.")


class MissingRequiredKeyError(Exception):
    """Raised when a required key is missing in the pipeline YAML configuration."""


class Unit(Enum):
    """Unit of a cadence interval."""

    FRAME = "frame"
    SECOND = "second"
    MINUTE = "minute"
    HOUR = "hour"


def to_seconds(value: int, unit: Unit) -> float:
    """Cast a value in the given unit to seconds."""
    match unit:
        case Unit.SECOND:
            return value * SECOND
        case Unit.MINUTE:
            return value * MINUTE
        case Unit.HOUR:
            return value * HOUR
        case _:
            raise ValueError(f"Cannot convert {unit} to seconds")


class OnceAtEnd(BaseModel):
    """A `cadence.when` option that triggers the pipeline at the natural end of the data source.

    Examples:
        - For a bounded source (e.g., a ROS 2 bag), the pipeline runs once at the final timestamp.
        - For a live stream, the pipeline runs once when the stream terminates.

    """


class Frequency(BaseModel):
    """A `cadence.when` option that triggers the pipeline at a fixed frequency.

    Examples:
        - Every 5 minutes.
        - Every 30 frames.

    """

    every: int = Field(gt=0, strict=True)
    unit: Unit

    def to_seconds(self) -> float:
        """Convert the frequency interval to seconds, if applicable."""
        return to_seconds(self.every, self.unit)


class Lookback(BaseModel):
    """A lookback window defining how far back in time to consider data for gates and tasks.

    Examples:
        - The last 10 frames.
        - The last 5 minutes.

    """

    last: int = Field(ge=0, strict=True)
    unit: Unit

    def to_seconds(self) -> float:
        """Convert the lookback window to seconds, if applicable."""
        return to_seconds(self.last, self.unit)

    @staticmethod
    def build(config: dict[str, Any]) -> "Lookback":
        """Build a Lookback instance from the value of a 'lookback' key."""
        match config:
            case {"last": int(last), "unit": str(unit)}:
                return Lookback(last=last, unit=Unit(unit))
            case _:
                raise ValueError(f"Invalid 'lookback' value: {config}")


class OnEvent(BaseModel):
    """A `cadence.when` option that triggers on the rising edge of a boolean predicate.

    The predicate is a SQL boolean expression evaluated against each message of the
    cadence topic (the same table contract as the `gates.sql` gate). The pipeline fires
    once at the timestamp where the predicate transitions from False to True, so a
    condition that stays true across many consecutive messages counts as a single event.

    An optional `debounce` window coalesces events that occur closer together than the
    window, so bursty conditions do not produce a run per message.

    Examples:
        - Fire when `linear_acceleration_x < -10` (a hard deceleration event).

    """

    predicate: str = Field(min_length=1)
    debounce: Lookback | None = None
    forward: Lookback | None = None

    @field_validator("debounce", "forward")
    @classmethod
    def require_time_unit(cls, value: Lookback | None) -> Lookback | None:
        """Event delays are elapsed time, not frame counts."""
        if value is not None and value.unit == Unit.FRAME:
            raise ValueError("Event debounce and forward windows require a time unit")
        return value

    def min_gap_seconds(self) -> float:
        """Minimum seconds required between consecutive events; 0 if no debounce is set."""
        return self.debounce.to_seconds() if self.debounce else 0.0

    def forward_seconds(self) -> float:
        """Seconds to buffer forward before firing an event on a live stream.

        On a bounded source this is unused (the whole source is already available). On a
        live stream it delays firing so the post-window after an event has been captured
        before the pipeline runs. 0 if unset.
        """
        return self.forward.to_seconds() if self.forward else 0.0


class Cadence(BaseModel):
    """Specify how often the pipeline runs and which topic determines its cadence.

    Examples:
        - Run the pipeline once every 30 frames of the `/camera/image` topic.
        - Run the pipeline once at the final timestamp of the `/lidar/points` topic.

    """

    topic: str = Field(min_length=1)
    when: OnceAtEnd | Frequency | OnEvent

    @staticmethod
    def build(config: dict[str, Any]) -> "Cadence":
        """Build a Cadence instance from the value of a 'cadence' key."""
        match config["when"]:
            case "once_at_end":
                when = OnceAtEnd()
            case {"every": int(every), "unit": str(unit)}:
                when = Frequency(every=every, unit=Unit(unit))
            case {"on_event": {"predicate": str(predicate), **rest}}:
                debounce = Lookback.build(rest["debounce"]) if "debounce" in rest else None
                forward = Lookback.build(rest["forward"]) if "forward" in rest else None
                when = OnEvent(predicate=predicate, debounce=debounce, forward=forward)
            case when:
                raise ValueError(f"Invalid 'when' value: {when}")
        return Cadence(topic=config["topic"], when=when)


class Operator(abc.ABC):
    """Abstract base class for gate and task operators."""

    # Attributes set during Pipeline.build
    _name: str
    _pipeline: str
    _site: str
    _asset: str
    _path: str
    _log_id: str
    _upload: bool

    @property
    def name(self) -> str:
        """The name of the operator."""
        return self._name

    @property
    def pipeline(self) -> str:
        """The name of the parent pipeline."""
        return self._pipeline

    @property
    def site(self) -> str:
        """The name of the deployment site."""
        return self._site

    @property
    def asset(self) -> str:
        """The name of the asset in the deployment site."""
        return self._asset

    @property
    def path(self) -> str:
        """The filesystem path or URL to the data source."""
        return self._path

    @property
    def log_id(self) -> str:
        """A unique identifier for the path of an asset in a deployment site."""
        return self._log_id

    @property
    def upload(self) -> bool:
        """Whether to upload artifacts to remote storage."""
        return self._upload

    @abc.abstractmethod
    def setup(self, path: str, **kwargs) -> None:  # noqa: ANN003
        """Initialize the operator using the given data source.

        Called immediately after construction to set up any resources that depend on
        the data source, such as a SourceFactory, TopicRegistry, etc.

        Args:
            path: Filesystem path or URL to the data source.
            **kwargs: Additional parameters for setup.

        """

    @staticmethod
    def build(
        pipeline: str,
        site: str,
        asset: str,
        path: str,
        config: dict[str, Any],
    ) -> "Operator":
        """Build an Operator instance from a config dictionary of a gate or task.

        Args:
            pipeline (str): The name of the pipeline.
            site (str): The name of the deployment site.
            asset (str): The name of the asset in the deployment site.
            path (str): Filesystem path or URL to the data source.
            config (dict[str, Any]): Configuration dictionary for the operator.

        Returns:
            Operator: The constructed Operator instance.

        """
        module_path = module.canonical(config["module"])
        module.import_module(module_path).register()
        cls = module.global_registry[module_path]
        instance: Operator = cls(**config.get("args", {}))
        instance.setup(path=path, **config.get("setup", {}))

        name = config.get("name", artifacts.to_lower_snake_case(cls.__name__))
        if not artifacts.is_lower_snake_case(name):
            raise ValueError(f"Operator name '{name}' is not in lower_snake_case format.")
        instance._name = name
        instance._pipeline = pipeline
        instance._site = site
        instance._asset = asset
        instance._path = path
        instance._log_id = artifacts.generate_log_uuid(site, asset, path)

        instance._upload = config.get("upload", False)
        # TODO: support upload for gates
        if isinstance(instance, Gate) and instance.upload:
            logging.warning(
                "Upload option for gates is currently not supported and will be ignored."
            )

        return instance


class Gate(Operator):
    """Abstract base class for gating operators.

    A gate determines whether downstream tasks should be executed based on evaluated criteria.

    """

    @abc.abstractmethod
    def evaluate(self, asof_seconds: float, lookback: Lookback | None) -> bool:
        """Evaluate the gating criteria at a specific point in time.

        Args:
            asof_seconds (float): The timestamp (in seconds) at which to evaluate the gate.
            lookback (Lookback | None): The lookback window defining how far back to consider data.
                If None, all available data up to `asof_seconds` should be considered. Some gates
                may not support lookback and will ignore this argument.

        Returns:
            True if the gate criteria is met.

        """

    def annotations(self) -> dict[str, Any]:
        """Return details about the latest evaluation for downstream tasks.

        When every gate passes, the pipeline exposes each gate's annotations to tasks as
        `Task.gate_annotations[<gate name>]`, e.g. a label to write next to a log slice.
        Keyed by gate name so two gates reporting the same fields never overwrite each
        other. Gates that have nothing to share keep this default.

        """
        return {}


class Task(Operator):
    """Abstract base class for task operators.

    A task performs a specific action when executed, such as sending an email or generating a GIF.

    """

    # Read-only annotations of the gates that let this execution run, keyed by gate name
    # (see `Gate.annotations`).
    gate_annotations: Mapping[str, Any] = MappingProxyType({})

    # True for tasks that read a recorded log file (MCAP, rosbag, db3) directly. A live
    # subscription's source is the sink buffer, not a bag file, so these are refused on
    # standing pipelines (`bagel_mcp.sink.startup.subscribe_with_pipeline`).
    needs_recorded_log: ClassVar[bool] = False

    @abc.abstractmethod
    def execute(self, asof_seconds: float, lookback: Lookback | None) -> list[pathlib.Path] | None:
        """Execute the task at a specific point in time.

        Args:
            asof_seconds (float): The timestamp (in seconds) at which to execute the task.
            lookback (Lookback | None): The lookback window defining how far back to consider data.
                If None, all available data up to `asof_seconds` should be considered. Some tasks
                may not support lookback and will ignore this argument.

        Returns:
            list[pathlib.Path] | None: The paths to any generated artifacts. If None, the task does
                not produce any artifacts. An artifact could be a file or directory path.

        """


class ArtifactMixin:
    """Mixin for tasks that create artifacts, providing the canonical artifact path.

    Guarantees a consistent naming convention across tasks: every artifact lands under
    ``pipeline=<name>/task=<name>/datestr=<date>/site=<site>/asset=<asset>/log_id=<id>/``
    in the artifact directory. Expects to be mixed into an `Operator` subclass (it uses
    the operator's `pipeline`, `name`, `site`, `asset`, and `log_id` attributes).
    """

    def artifact_path(self, asof_seconds: float, extension: str | None = None) -> pathlib.Path:
        """Return the canonical artifact path for this task at the given timestamp.

        The parent directory is created if it does not exist, so the caller can write
        to the returned path directly.

        Args:
            asof_seconds (float): The timestamp (in seconds) the artifact corresponds to.
            extension (str | None, optional): The file extension (e.g. ".csv"). If None,
                the path has no extension -- used for directory artifacts such as bags.

        Returns:
            pathlib.Path: The artifact path, with its parent directory created.

        """
        path = artifacts.pipeline_task_artifact_path(
            self.pipeline,
            self.name,
            self.site,
            self.asset,
            self.log_id,
            asof_seconds,
            extension,
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        return path


class PipelineConfig(BaseModel):
    """Validate configuration before operators acquire resources or produce effects."""

    model_config = ConfigDict(extra="forbid")
    name: str = Field(pattern=r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
    site: str = Field(pattern=r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
    asset: str = Field(pattern=r"^[a-z0-9]+(?:_[a-z0-9]+)*$")
    path: str = Field(min_length=1)
    allow_failure: bool = Field(strict=True)
    cadence: dict[str, Any]
    gates: list[dict[str, Any]] = Field(default_factory=list)
    tasks: list[dict[str, Any]]
    source_args: dict[str, Any] = Field(default_factory=dict)
    report_progress: bool = False


def _shared_source_options(config: dict[str, Any]) -> dict[str, Any]:
    """Normalize legacy setup options and reject conflicting source interpretations."""
    options = dict(config["source_args"])
    operators = [*config["gates"], *config["tasks"]]
    for operator in operators:
        if "lookback" in operator:
            Lookback.build(operator["lookback"])
        for key, value in operator.get("setup", {}).items():
            if key in options and options[key] != value:
                raise ValueError(f"Conflicting source option {key!r}; use shared source_args")
            options[key] = value
    for operator in operators:
        operator["setup"] = {**options, **operator.get("setup", {})}
    return options


class Pipeline:
    """A data processing pipeline consisting of gates and tasks.

    It runs at specified intervals based on a cadence, evaluates gates,
    and executes tasks if the gates pass.

    """

    def __init__(  # noqa: PLR0913
        self,
        name: str,
        site: str,
        asset: str,
        path: str,
        allow_failure: bool,
        cadence: Cadence,
        gates: list[tuple[Gate, Lookback | None]],
        tasks: list[tuple[Task, Lookback | None]],
        report_progress: bool,
        source_args: dict[str, Any] | None = None,
    ) -> None:
        """Initialize a Pipeline instance.

        Args:
            name (str): The name of the pipeline, in lower_snake_case format.
            site (str): The name of the deployment site, in lower_snake_case format.
            asset (str): The name of the asset in the deployment site, in lower_snake_case format.
            path (str): Filesystem path or URL to the data source.
            allow_failure (bool): Whether to continue executing pipeline runs if a run fails.
            cadence (Cadence): How often to run the pipeline.
            gates (list[tuple[Gate, Lookback  |  None]]): List of gating operators and their
                lookback windows.
            tasks (list[tuple[Task, Lookback  |  None]]): List of task operators and their
                lookback windows.
            report_progress (bool): Whether to report progress during artifact uploads.
            source_args: Shared source decoding and timestamp options.

        """
        if not artifacts.is_lower_snake_case(name):
            raise ValueError(f"Pipeline name '{name}' is not in lower_snake_case format.")
        self._name = name

        if not artifacts.is_lower_snake_case(site):
            raise ValueError(f"Site name '{site}' is not in lower_snake_case format.")
        self._site = site

        if not artifacts.is_lower_snake_case(asset):
            raise ValueError(f"Asset name '{asset}' is not in lower_snake_case format.")
        self._asset = asset

        self._path = path
        self._allow_failure = allow_failure
        self._cadence = cadence
        self._gates = gates
        self._tasks = tasks

        self._report_progress = report_progress
        self._artifacts = []
        self._produced: list[pathlib.Path] = []
        self._source_args = source_args or {}
        self.summary = RunSummary()

    @property
    def name(self) -> str:
        """The name of the pipeline."""
        return self._name

    @property
    def site(self) -> str:
        """The name of the deployment site."""
        return self._site

    @property
    def asset(self) -> str:
        """The name of the asset in the deployment site."""
        return self._asset

    @property
    def allow_failure(self) -> bool:
        """Whether a failed fire is tolerated (False stops the run on the first failure)."""
        return self._allow_failure

    @property
    def tasks(self) -> list["Task"]:
        """The pipeline's task operators, in execution order."""
        return [task for task, _ in self._tasks]

    @property
    def cadence(self) -> Cadence:
        """How often to run the pipeline."""
        return self._cadence

    def _asof_timestamps(self) -> Iterator[float]:
        source = SourceContext.build(self._path, self._source_args)

        logging.info("Gathering timestamps for pipeline '%s'...", self.name)
        relation = source.dataset.to_duckdb(
            factory=source.factory,
            registry=source.registry,
            topics=[self.cadence.topic],
            start_seconds=None,
            end_seconds=None,
        )
        if isinstance(self.cadence.when, OnEvent):
            yield from self._event_timestamps(relation, self.cadence.when)
            return

        if isinstance(self.cadence.when, OnceAtEnd):
            row = relation.aggregate(f'max("{settings.TIMESTAMP_SECONDS_COLUMN_NAME}")').fetchone()
            if row and row[0] is not None:
                yield float(row[0])
        else:
            last_run_at = None
            timestamps = windows.relation_rows(
                relation.project(settings.TIMESTAMP_SECONDS_COLUMN_NAME).order(
                    settings.TIMESTAMP_SECONDS_COLUMN_NAME
                )
            )
            for i, (timestamp_seconds,) in enumerate(timestamps):
                match self.cadence.when.unit:
                    case Unit.FRAME:
                        if i % self.cadence.when.every == 0:
                            yield timestamp_seconds
                    case _:
                        if (
                            last_run_at is None
                            or timestamp_seconds - last_run_at >= self.cadence.when.to_seconds()
                        ):
                            last_run_at = timestamp_seconds
                            yield timestamp_seconds

    def _event_timestamps(
        self, relation: duckdb.DuckDBPyRelation, when: OnEvent
    ) -> Iterator[float]:
        """Yield rising-edge timestamps where `when.predicate` transitions False -> True.

        The predicate is evaluated per message of the cadence topic. A condition that
        stays true across consecutive messages fires a single event at its onset.
        Consecutive events closer together than the debounce window are coalesced.
        """
        ts_column = settings.TIMESTAMP_SECONDS_COLUMN_NAME
        rows = windows.relation_rows(query.predicate_hits(relation, ts_column, when.predicate))
        yield from windows.iter_rising_edges(rows, when.min_gap_seconds())

    def run_at(self, asof_seconds: float, *, capture_owner: object = _DISK_CAPTURE_OWNER) -> None:
        """Run the pipeline at the given timestamp (in seconds)."""
        try:
            if all(gate.evaluate(asof_seconds, lookback) for gate, lookback in self._gates):
                annotations: dict[str, Any] = {}
                for gate, _ in self._gates:
                    if gate_annotations := gate.annotations():
                        if gate.name in annotations:
                            raise ValueError(
                                f"Two annotating gates share the name {gate.name!r}; give "
                                "each a distinct `name` so their records stay apart"
                            )
                        annotations[gate.name] = gate_annotations
                for task, lookback in self._tasks:
                    # A deep copy per task: nested records must not be shared with the
                    # gate or with the next task.
                    task.gate_annotations = MappingProxyType(copy.deepcopy(annotations))
                    metadata, owner = _capture_owner(capture_owner)
                    produced = task.execute(asof_seconds, lookback)
                    if produced:
                        self._produced.extend(produced)
                        _stamp_capture_outputs(metadata, produced, owner)
                    if task.upload and produced and self.can_upload_artifacts():
                        self._artifacts.extend(produced)
                self.summary.succeeded += 1
                logging.info(
                    "Pipeline '%s' executed when topic '%s' received message at %.4f seconds",
                    self.name,
                    self.cadence.topic,
                    asof_seconds,
                )
            else:
                self.summary.skipped += 1
                logging.info(
                    "Pipeline '%s' skipped when topic '%s' received message at %.4f seconds",
                    self.name,
                    self.cadence.topic,
                    asof_seconds,
                )
        except Exception as e:
            self.summary.failed += 1
            self.summary.errors.append(f"At {asof_seconds}: {type(e).__name__}: {e}")
            if not self._allow_failure:
                raise
            logging.error(
                "Pipeline '%s' failed when topic '%s' received message at %.4f seconds: %s",
                self.name,
                self.cadence.topic,
                asof_seconds,
                str(e),
            )

    def run_all(self) -> list[pathlib.Path]:
        """Run the pipeline at all applicable timestamps based on its cadence.

        Returns:
            The artifact paths produced by the pipeline's tasks across all runs.

        """
        for asof_seconds in self._asof_timestamps():
            self.run_at(asof_seconds)
        logging.info("Pipeline '%s' completed.", self.name)

        if self._artifacts:
            self.upload_artifacts()
            logging.info("Uploaded artifacts for pipeline '%s'.", self.name)

        return self._produced

    @staticmethod
    def build(config: dict[str, Any]) -> "Pipeline":
        """Build a Pipeline instance from a YAML definition."""
        required_keys = ["name", "site", "asset", "path", "allow_failure", "cadence", "tasks"]
        missing_keys = [key for key in required_keys if key not in config]
        if missing_keys:
            raise MissingRequiredKeyError(", ".join(missing_keys))

        config = PipelineConfig.model_validate(config).model_dump()
        cadence = Cadence.build(config["cadence"])
        source_args = _shared_source_options(config)

        pipeline = config["name"]
        site = config["site"]
        asset = config["asset"]
        path = config["path"]

        gates = []
        for gate_config in config.get("gates", []):
            gate = Gate.build(pipeline, site, asset, path, gate_config)
            lookback = None
            if "lookback" in gate_config:
                lookback = Lookback.build(gate_config["lookback"])
            gates.append((gate, lookback))

        if "tasks" not in config:
            raise MissingRequiredKeyError("tasks")
        tasks = []
        for task_config in config["tasks"]:
            task = Task.build(pipeline, site, asset, path, task_config)
            lookback = None
            if "lookback" in task_config:
                lookback = Lookback.build(task_config["lookback"])
            tasks.append((task, lookback))

        return Pipeline(
            name=pipeline,
            site=site,
            asset=asset,
            path=path,
            allow_failure=config["allow_failure"],
            cadence=cadence,
            gates=gates,
            tasks=tasks,
            report_progress=config.get("report_progress", False),
            source_args=source_args,
        )

    def can_upload_artifacts(self) -> bool:
        """Check if the pipeline is configured to upload artifacts."""
        if not settings.EXTELLIGENCE_S3_BUCKET_NAME:
            logging.warning(
                "Cannot upload artifacts for pipeline '%s' because 'EXTELLIGENCE_S3_BUCKET_NAME' is not set",  # noqa: E501
                self.name,
            )
            return False

        return True

    def upload_artifacts(self) -> None:
        """Upload generated artifacts to remote storage."""
        for path in self._artifacts:
            self._upload(path)
        self._artifacts = []

    def _upload(self, path: pathlib.Path) -> None:
        if not path.exists():
            raise FileNotFoundError(path)

        source_files = []

        if path.is_file():
            source_files.append(path)
        elif path.is_dir():
            source_files.extend([p for p in path.rglob("*") if p.is_file()])

        s3_client = boto3.client("s3", region_name=settings.EXTELLIGENCE_S3_BUCKET_REGION)

        for local_file in source_files:
            local_sha256 = artifacts.checksum_sha256(local_file)
            s3_key = artifacts.artifact_s3_key(local_file)

            try:
                response = s3_client.get_object_attributes(
                    Bucket=settings.EXTELLIGENCE_S3_BUCKET_NAME,
                    Key=s3_key,
                    ObjectAttributes=["Checksum"],
                )
                checksum = response.get("Checksum", {})
                remote_sha256 = checksum.get("ChecksumSHA256")
                if remote_sha256 == local_sha256:
                    logging.info(
                        "'%s' already exists in S3 with matching SHA-256, skipping upload", s3_key
                    )
                    continue
            except botocore.exceptions.ClientError as e:
                if e.response["Error"]["Code"] == "NoSuchKey":
                    pass  # Object does not exist, proceed to upload
                else:
                    raise e

            bar = progress.Progress(
                local_file,
                s3_key,
                local_file.stat().st_size,
                "local file",
                "s3 file",
                self._report_progress,
            )

            s3_client.upload_file(
                Filename=str(local_file),
                Bucket=settings.EXTELLIGENCE_S3_BUCKET_NAME,
                Key=s3_key,
                Callback=bar,
                ExtraArgs={"ChecksumAlgorithm": "SHA256"},
            )
