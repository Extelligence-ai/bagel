"""Dependency injection framework and the global module registry."""

import importlib
import inspect
import logging
from collections.abc import Callable
from typing import Any, Protocol

# A global module registry mapping module names to their constructors.
global_registry: dict[str, Callable[..., object]] = {}

# The package was called `src` before 2.5.0; saved pipelines and capabilities
# written against that name (`module: src.pipeline.tasks...`) keep working.
_LEGACY_PACKAGE = "src"
_PACKAGE = __name__.split(".", 1)[0]


def canonical(import_path: str) -> str:
    """Return the current import path for a module, translating the pre-2.5 ``src.`` prefix.

    Args:
        import_path (str): A dotted module path, possibly rooted at the old ``src`` package.

    Returns:
        str: The same path rooted at ``bagel_mcp``.

    """
    if import_path == _LEGACY_PACKAGE or import_path.startswith(f"{_LEGACY_PACKAGE}."):
        translated = _PACKAGE + import_path[len(_LEGACY_PACKAGE) :]
        logging.warning("Module path %r is deprecated since 2.5.0; use %r", import_path, translated)
        return translated
    return import_path


# Top-level packages that only an optional extra installs, mapped to that extra.
OPTIONAL_PACKAGE_EXTRAS = {
    "rosbags": "ros",
    "lz4": "ros",
    "pyulog": "px4",
    "git": "px4",
    "pymavlink": "ardupilot",
    "orangebox": "betaflight",
    "asammdf": "automotive",
    "can": "automotive",
    "cantools": "automotive",
    "influxdb_client_3": "iot",
    "paho": "iot",
    "rerun": "viz",
    "azure": "upload",
    "google": "upload",
    "wasmtime": "cloudini",
    "cv2": "cv",
    "PIL": "cv",
    "torch": "cv",
    "transformers": "cv",
    "onnxruntime": "biscuit",
}


# Packages that only the Docker images install, because they serve features that
# need a ROS stack (live rosbridge topics), mapped to the image to run.
DOCKER_ONLY_PACKAGES = {"roslibpy": "ros2-kilted"}


def _docker_only_hint(import_path: str, package: str) -> str:
    image = "ros1-noetic" if ".ros1." in f".{import_path}." else DOCKER_ONLY_PACKAGES[package]
    return (
        f"{import_path} streams live ROS topics, which run in the Bagel Docker images, not "
        f"a pip install (pip covers recorded files). Start one with: git clone "
        f"https://github.com/Extelligence-ai/bagel.git && cd bagel && docker compose run "
        f"--service-ports {image}, then connect your client to http://localhost:8000/sse."
    )


def import_module(import_path: str) -> "Module":
    """Import a module, naming the extra to install when an optional package is missing.

    Raises:
        ModuleNotFoundError: With the install command, when the missing package
            belongs to an optional extra.

    """
    try:
        return importlib.import_module(import_path)
    except ModuleNotFoundError as error:
        package = (error.name or "").split(".")[0]
        if package in DOCKER_ONLY_PACKAGES:
            raise ModuleNotFoundError(
                _docker_only_hint(import_path, package), name=error.name
            ) from error
        extra = OPTIONAL_PACKAGE_EXTRAS.get(package)
        if extra is None:
            raise
        raise ModuleNotFoundError(
            f"{import_path} needs the optional '{package}' package. Install it with: "
            f"pip install 'bagel-mcp[{extra}]' (uv sync --extra {extra} in a checkout). "
            "In Docker, pull the latest Bagel image.",
            name=error.name,
        ) from error


class Module(Protocol):
    """Protocol for an import module that can be registered."""

    def register() -> None:
        """Register the module's constructor by its name."""


def provide(import_path: str, args: dict[str, Any]) -> object:
    """Provide an instance of a module based on the base module and data source.

    Args:
        import_path (str): The import path of the module.
        args (dict[str, Any]): Arguments to pass to the module constructor.

    Returns:
        object: An instance of the module.

    """
    import_path = canonical(import_path)
    module: Module = import_module(import_path)
    module.register()
    return construct(global_registry[import_path], args)


def construct(constructor: Callable[..., object], args: dict[str, Any]) -> object:
    """Construct an instance of a module.

    Args:
        constructor (Callable[..., object]): The constructor of the module.
        args (dict[str, Any]): Arguments to pass to the constructor.

    Raises:
        ValueError: If there are missing required constructor arguments.

    Returns:
        object: An instance of the module.

    """
    signature = inspect.signature(constructor)
    unexpected_args = list(set(args) - set(signature.parameters))
    if unexpected_args:
        logging.debug(
            "Ignoring unexpected constructor arguments: %s",
            ", ".join(unexpected_args),
        )
    missing_args = [
        param.name
        for param in signature.parameters.values()
        if param.default is param.empty and param.name not in args
    ]
    if missing_args:
        raise ValueError(f"Missing required constructor arguments: {', '.join(missing_args)}")
    return constructor(**{k: v for k, v in args.items() if k in signature.parameters})
