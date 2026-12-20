"""Pipeline version: the semantic version is hashed into lineage, the git SHA is metadata."""

from __future__ import annotations

import os
import subprocess
from functools import lru_cache
from importlib.metadata import PackageNotFoundError, version

from stacpipe import __version__


def pipeline_version() -> str:
    """Semantic package version used in caches and output items."""
    try:
        return version("stacpipe")
    except PackageNotFoundError:
        return __version__


@lru_cache(maxsize=1)
def git_sha() -> str | None:
    """Short git SHA if available; injected via STACPIPE_GIT_SHA inside Lambda or images."""
    from_env = os.environ.get("STACPIPE_GIT_SHA")
    if from_env:
        return from_env.strip()
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return result.stdout.strip() or None


@lru_cache(maxsize=1)
def git_dirty() -> bool | None:
    try:
        result = subprocess.run(
            ["git", "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return bool(result.stdout.strip())


def build_info() -> dict:
    """Non-hashed provenance recorded in items and summaries."""
    return {
        "pipeline_version": pipeline_version(),
        "git_sha": git_sha(),
        "git_dirty": git_dirty(),
    }
