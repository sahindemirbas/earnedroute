"""Find roster.yaml and policy.yaml.

Order: an explicit path (--roster, --policy), then the current folder
(./roster.yaml, then ./config/roster.yaml), then the defaults packaged with
earnedroute. The packaged defaults are mock-only, so a fresh `pip install`
can run the sample job without any key.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # importlib.resources.abc exists only from Python 3.11
    from importlib.abc import Traversable

KINDS = ("roster", "policy", "sample_job")


def packaged_default(kind: str) -> Traversable:
    """The packaged default file as an importlib.resources Traversable (works from a zip too)."""
    if kind not in KINDS:
        raise ValueError(f"unknown config kind '{kind}'")
    return resources.files("earnedroute").joinpath("defaults", f"{kind}.yaml")


def packaged_text(kind: str) -> str:
    return packaged_default(kind).read_text(encoding="utf-8")


def find_config(kind: str, explicit: str | Path | None = None, cwd: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    here = Path.cwd() if cwd is None else Path(cwd)
    for candidate in (here / f"{kind}.yaml", here / "config" / f"{kind}.yaml"):
        if candidate.is_file():
            return candidate
    default = packaged_default(kind)
    # Loaders take a file path; a normal install yields one. Use packaged_text() for zip installs.
    return default if isinstance(default, Path) else Path(str(default))
