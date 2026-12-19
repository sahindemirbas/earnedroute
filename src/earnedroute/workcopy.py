"""Working copies of a job's workspace, listings for the orchestrator, and change summaries.

By default a workspace job never touches the user's folder: the run works on a
copy under the runs directory, and the summary shows what changed against the
original. `in_place=True` works in the folder itself.

The reviewer agent gets its own throwaway copy of the worker's folder. The
read-only tool set removes the write tools, but an allowed command (python, for
example) can still write files, so the copy is what keeps the reviewer from
changing the work it checks. Reviewer-only files (Subtask.reviewer_files, such as
acceptance tests the worker must not see) are written into that copy only.
"""

from __future__ import annotations

import difflib
import shutil
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from .tools import FileChanges, diff_snapshots, snapshot

# Folders left out of working copies and listings: version control, environments, caches.
COPY_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
    }
)
LISTING_MAX_ENTRIES = 200
DIFF_MAX_FILE_BYTES = 500_000


def _ignore(_dir: str, names: list[str]) -> set[str]:
    return {n for n in names if n in COPY_SKIP_DIRS}


def copy_tree(source: str | Path, target: str | Path) -> Path:
    """Copy a workspace (without the COPY_SKIP_DIRS folders). Symlinks are copied as links."""
    target = Path(target)
    shutil.copytree(Path(source), target, symlinks=True, ignore=_ignore)
    return target.resolve()


def tracked_snapshot(root: str | Path) -> dict[str, str]:
    """snapshot() without the folders a working copy leaves out, so copy and original compare."""
    return {path: digest for path, digest in snapshot(Path(root)).items() if not set(Path(path).parts) & COPY_SKIP_DIRS}


def workspace_listing(root: str | Path, limit: int = LISTING_MAX_ENTRIES) -> str:
    """File tree with sizes for the orchestrator prompt, capped at `limit` files."""
    root = Path(root)
    files: list[str] = []
    total = 0
    for path in sorted(root.rglob("*")):
        rel = path.relative_to(root)
        if set(rel.parts) & COPY_SKIP_DIRS or path.is_dir():
            continue
        total += 1
        if len(files) < limit:
            try:
                size = path.lstat().st_size
            except OSError:
                size = 0
            files.append(f"{rel.as_posix()} ({size} bytes)")
    if not files:
        return "(empty folder)"
    if total > len(files):
        files.append(f"... and {total - len(files)} more files not listed")
    return "\n".join(files)


def check_reviewer_path(rel: str) -> str:
    """A reviewer-only file path: relative, inside the workspace, not in a skipped folder. Returns it in posix form."""
    path = Path(rel)
    if not rel or path.is_absolute() or ".." in path.parts or set(path.parts) & COPY_SKIP_DIRS:
        raise ValueError(f"reviewer-only file '{rel}' must be a relative path inside the workspace")
    return path.as_posix()


@contextmanager
def throwaway_copy(
    source: str | Path, prefix: str = "earnedroute-review-", overlay: Mapping[str, str] | None = None
) -> Iterator[Path]:
    """A temporary copy of `source` that is deleted afterwards.

    `overlay` maps relative paths to text written into the copy after copying (reviewer-only files). A file
    the worker created at the same path is overwritten in the copy; the source folder is never touched.
    """
    with tempfile.TemporaryDirectory(prefix=prefix) as tmp:
        copy = copy_tree(source, Path(tmp) / "workspace")
        for rel, content in (overlay or {}).items():
            dest = copy / check_reviewer_path(rel)
            if dest.is_symlink() or dest.is_file():
                dest.unlink()
            elif dest.is_dir():
                shutil.rmtree(dest)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.parent.resolve().is_relative_to(copy):
                raise ValueError(f"reviewer-only file '{rel}': a folder on its path leads outside the copy")
            dest.write_text(content, encoding="utf-8")
        yield copy


def _line_counts(old: Path | None, new: Path | None) -> str:
    try:
        sizes = [p.stat().st_size for p in (old, new) if p is not None]
        if any(s > DIFF_MAX_FILE_BYTES for s in sizes):
            return ""
        a = old.read_text(encoding="utf-8").splitlines() if old is not None else []
        b = new.read_text(encoding="utf-8").splitlines() if new is not None else []
    except (OSError, UnicodeDecodeError):
        return ""
    added = removed = 0
    for line in difflib.unified_diff(a, b, lineterm="", n=0):
        if line.startswith("+") and not line.startswith("+++"):
            added += 1
        elif line.startswith("-") and not line.startswith("---"):
            removed += 1
    return f" (+{added} -{removed} lines)"


@dataclass
class WorkingCopy:
    """Where a workspace job runs and how to summarise what it changed."""

    source: Path
    path: Path
    in_place: bool
    before: Mapping[str, str] = field(default_factory=dict)

    @classmethod
    def prepare(cls, source: str | Path, *, in_place: bool, runs_dir: str | Path, run_id: str) -> WorkingCopy:
        src = Path(source).resolve()
        if not src.is_dir():
            raise ValueError(f"workspace '{source}' is not a folder")
        if in_place:
            return cls(src, src, True, tracked_snapshot(src))
        target = Path(runs_dir) / run_id / "workspace"
        if target.exists():
            raise ValueError(f"working copy folder {target} already exists; use another run id or runs folder")
        target.parent.mkdir(parents=True, exist_ok=True)
        path = copy_tree(src, target)
        return cls(src, path, False, tracked_snapshot(path))

    def changes(self) -> FileChanges:
        return diff_snapshots(self.before, tracked_snapshot(self.path))

    def summary_lines(self) -> list[str]:
        """One line per changed file. Line counts compare against the original folder (copy mode)."""
        changes = self.changes()
        lines = []
        for rel in changes.all:
            if rel in changes.added:
                kind, old, new = "added", None, self.path / rel
            elif rel in changes.deleted:
                kind, old, new = "deleted", (None if self.in_place else self.source / rel), None
            else:
                kind, old, new = "modified", (None if self.in_place else self.source / rel), self.path / rel
            counts = "" if (self.in_place and kind != "added") else _line_counts(old, new)
            lines.append(f"{kind:<9} {rel}{counts}")
        return lines
