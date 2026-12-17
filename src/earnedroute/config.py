"""Find roster.yaml and policy.yaml.

Order: an explicit path (--roster, --policy), then the current folder
(./roster.yaml, then ./config/roster.yaml), then the defaults packaged with
earnedroute. The packaged defaults are mock-only, so a fresh `pip install`
can run the sample job without any key.
"""

from __future__ import annotations

from importlib import resources
from pathlib import Path

KINDS = ("roster", "policy", "sample_job")


def packaged_default(kind: str) -> Path:
    if kind not in KINDS:
        raise ValueError(f"unknown config kind '{kind}'")
    return Path(str(resources.files("earnedroute") / "defaults" / f"{kind}.yaml"))


def find_config(kind: str, explicit: str | Path | None = None, cwd: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit)
    here = Path.cwd() if cwd is None else Path(cwd)
    for candidate in (here / f"{kind}.yaml", here / "config" / f"{kind}.yaml"):
        if candidate.is_file():
            return candidate
    return packaged_default(kind)
