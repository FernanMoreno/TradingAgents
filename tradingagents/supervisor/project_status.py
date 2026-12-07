"""Read fixed Spec Kit metadata without exporting document prose."""

from __future__ import annotations

import re
from pathlib import Path

from tradingagents.supervisor.models import ProjectProgress

_FEATURE_NAME = re.compile(r"^(\d{3})-[a-z0-9][a-z0-9-]*$")
_TASK_BOX = re.compile(r"^\s*-\s+\[([ xX])\]")
_MAX_METADATA_BYTES = 1_000_000
_MAX_FEATURES = 50


def _regular_file(path: Path, root: Path) -> bool:
    if path.is_symlink() or not path.is_file():
        return False
    try:
        return path.resolve(strict=True).is_relative_to(root)
    except (OSError, RuntimeError):
        return False


def read_project_progress(project_root: str | Path) -> list[ProjectProgress]:
    """Read allowlisted Spec Kit filenames and count task boxes only.

    Text, links, paths and task descriptions are never returned to the caller.
    """
    root = Path(project_root).expanduser().resolve(strict=True)
    if not root.is_dir():
        raise ValueError("project root must be a directory")
    specs_dir = root / "specs"
    if specs_dir.is_symlink() or not specs_dir.is_dir():
        raise ValueError("allowlisted specs directory is unavailable")

    candidates: list[tuple[str, Path]] = []
    for entry in sorted(specs_dir.iterdir(), key=lambda path: path.name):
        match = _FEATURE_NAME.fullmatch(entry.name)
        if match is None or entry.is_symlink() or not entry.is_dir():
            continue
        candidates.append((match.group(1), entry))
    if not candidates:
        raise ValueError("no allowlisted feature metadata found")
    if len(candidates) > _MAX_FEATURES:
        raise ValueError("too many feature directories")

    identifiers = [identifier for identifier, _ in candidates]
    duplicate_ids = {identifier for identifier in identifiers if identifiers.count(identifier) > 1}
    result: list[ProjectProgress] = []
    for identifier, directory in candidates:
        if identifier in duplicate_ids:
            continue
        references: list[str] = []
        artifact_present: dict[str, bool] = {}
        task_text: str | None = None
        for filename in ("spec.md", "plan.md", "tasks.md"):
            path = directory / filename
            present = _regular_file(path, root)
            artifact_present[filename] = present
            if not present:
                continue
            if path.stat().st_size > _MAX_METADATA_BYTES:
                raise ValueError("allowlisted metadata exceeds size limit")
            references.append(f"specs/{directory.name}/{filename}:L1")
            if filename == "tasks.md":
                task_text = path.read_text(encoding="utf-8")

        if not any(artifact_present.values()):
            continue
        boxes = [
            match.group(1)
            for line in (task_text or "").splitlines()
            if (match := _TASK_BOX.match(line))
        ]
        result.append(
            ProjectProgress(
                spec_id=identifier,
                spec_present=artifact_present["spec.md"],
                plan_present=artifact_present["plan.md"],
                tasks_present=artifact_present["tasks.md"],
                checked_tasks=sum(mark.lower() == "x" for mark in boxes),
                open_tasks=sum(mark == " " for mark in boxes),
                references=references,
            )
        )
    return result
