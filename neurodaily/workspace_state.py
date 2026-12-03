"""Process-wide runtime directories for single-workspace service processes."""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import os
from pathlib import Path

from . import config

# HTTP request workers and the scheduler are threads of the same CLI process.
_runtime_output: Path | None = None


def _canonical(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _workspace_dir(config_path: str | Path | None) -> Path | None:
    if config_path is None:
        return None
    canonical = _canonical(config_path)
    if canonical == _canonical(config.Config.default_path()):
        return None
    key = hashlib.sha256(os.fsencode(canonical)).hexdigest()
    return Path(config.DEFAULT_DIRS["output"]).resolve() / "instances" / key


def workspace_lock_path(config_path: str | Path | None) -> Path:
    return (_workspace_dir(config_path) or Path(config.DEFAULT_DIRS["output"])) / ".serve.lock"


@contextmanager
def workspace_state(config_path: str | Path | None):
    """Select the workspace before starting the app, through service shutdown."""
    global _runtime_output
    previous = _runtime_output
    _runtime_output = _workspace_dir(config_path)
    try:
        yield
    finally:
        _runtime_output = previous


def runtime_output_dir() -> Path:
    return _runtime_output or Path(config.DEFAULT_DIRS["output"])


def isolated_workspace_active() -> bool:
    return _runtime_output is not None


def report_output_dir(configured: str | None) -> str:
    if configured and (_runtime_output is None or _canonical(configured) != _canonical(config.DEFAULT_DIRS["output"])):
        return configured
    return str(runtime_output_dir())
