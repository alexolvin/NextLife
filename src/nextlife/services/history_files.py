"""File side of history retention. Only the directories listed in RetentionTargets.

A dated evidence directory is removed when its name is a day strictly before
the cutoff date. Other files go when their mtime is strictly before the cutoff
instant. Photos inside a live item directory, and variant files still referenced
by a live item, are never removed.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

_DAY_DIR = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_STAMP_DIR = re.compile(r"^(\d{4})(\d{2})(\d{2})T")
_BACKUP_DIR = re.compile(r"^app_pre_(\d{4})(\d{2})(\d{2})_")
_KEEP_FILE_NAMES = {"settings.json", ".env"}
_ARTIFACT_DIR_NAMES = {"evidence", "recon", "reports", "tmp", "screenshots", "canaries"}
_WORKSPACE = Path(__file__).resolve().parent.parent.parent.parent
_DEPLOY_ROOT = Path("/opt/nextlife/app")


@dataclass
class RetentionTargets:
    """Directories this purge may modify. Paths outside the list are ignored."""

    media_roots: list[Path] = field(default_factory=list)
    artifact_roots: list[Path] = field(default_factory=list)
    log_files: list[Path] = field(default_factory=list)
    backup_root: Path | None = None
    _seen: set[Path] = field(default_factory=set)

    def _add_dir(self, bucket: list[Path], path: Path) -> None:
        try:
            if not path.is_dir():
                return
            resolved = path.resolve()
        except OSError:
            return
        if resolved in self._seen or resolved == Path("/") or len(resolved.parts) < 3:
            return
        self._seen.add(resolved)
        bucket.append(resolved)

    def add_data_dir(self, data_dir: Path) -> None:
        if not data_dir.is_dir():
            return
        self._add_dir(self.media_roots, data_dir / "media")
        for relative in ("android/evidence", "evidence", "recon"):
            self._add_dir(self.artifact_roots, data_dir / relative)
        log_file = data_dir / "server.log"
        if log_file.is_file():
            self.log_files.append(log_file)

    def add_project(self, root: Path) -> None:
        try:
            readable = root.is_dir() and os.access(root, os.R_OK | os.X_OK)
        except OSError:
            return
        if not readable:
            return
        self.add_data_dir(root / "data")
        for relative in ("evidence", ".agent/tmp", ".agent/reports/screenshots", ".agent/reports/canaries"):
            self._add_dir(self.artifact_roots, root / relative)


@dataclass
class PurgeStats:
    files_removed: int = 0
    dirs_removed: int = 0
    bytes_removed: int = 0
    skipped: int = 0
    roots: dict[str, dict[str, int]] = field(default_factory=dict)
    media_top: dict[str, int] = field(default_factory=dict)
    seen: set[str] = field(default_factory=set)

    def take(self, path: Path, root: Path, *, dry_run: bool, top: str = "") -> None:
        """Count and, unless dry_run, unlink. Each path is counted once."""
        if _protected_name(path):
            return
        try:
            key = str(path.resolve(strict=False))
            size = path.lstat().st_size
        except OSError:
            self.skipped += 1
            return
        if key in self.seen:
            return
        self.seen.add(key)
        if not dry_run:
            try:
                path.unlink()
            except OSError:
                self.skipped += 1
                return
        self.files_removed += 1
        self.bytes_removed += size
        bucket = self.roots.setdefault(str(root), {"files": 0, "dirs": 0, "bytes": 0})
        bucket["files"] += 1
        bucket["bytes"] += size
        if top:
            self.media_top[top] = self.media_top.get(top, 0) + 1

    def take_dir(self, root: Path) -> None:
        self.dirs_removed += 1
        bucket = self.roots.setdefault(str(root), {"files": 0, "dirs": 0, "bytes": 0})
        bucket["dirs"] += 1


def default_targets() -> RetentionTargets:
    """Data directory, the current checkout, and the deployed tree when readable."""
    from nextlife.core.config import get_data_dir
    from nextlife.core.secrets import lookup_env

    targets = RetentionTargets()
    configured = lookup_env("NEXTLIFE_DATA_DIR")
    targets.add_data_dir(Path(configured).expanduser() if configured else get_data_dir())
    targets.add_project(Path.cwd())
    for root in (_WORKSPACE, _DEPLOY_ROOT):
        targets.add_project(root)
    backup = Path(os.environ.get("NEXTLIFE_BACKUP_DIR", "/opt/nextlife/backups"))
    if backup.is_dir() and backup.name == "backups":
        resolved = backup.resolve()
        if resolved not in targets._seen and resolved != Path("/") and len(resolved.parts) >= 3:
            targets.backup_root = backup
    return targets


def _protected_name(path: Path) -> bool:
    return path.name in _KEEP_FILE_NAMES or "secrets" in path.parts


def _named_day(name: str) -> date | None:
    match = _DAY_DIR.match(name) or _STAMP_DIR.match(name)
    if match is None:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _mtime(path: Path) -> datetime | None:
    try:
        return datetime.fromtimestamp(path.lstat().st_mtime, UTC)
    except OSError:
        return None


def _remove_tree(root: Path, *, anchor: Path, dry_run: bool, stats: PurgeStats) -> None:
    """Delete a tree without following symlinks out of it."""
    if root.is_symlink() or not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        base = Path(dirpath)
        for name in filenames:
            stats.take(base / name, anchor, dry_run=dry_run)
        for name in list(dirnames):
            child = base / name
            if child.is_symlink():
                stats.take(child, anchor, dry_run=dry_run)
                continue
            if dry_run:
                stats.take_dir(anchor)
                continue
            try:
                child.rmdir()
                stats.take_dir(anchor)
            except OSError:
                stats.skipped += 1
    if dry_run:
        stats.take_dir(anchor)
        return
    try:
        root.rmdir()
        stats.take_dir(anchor)
    except OSError:
        stats.skipped += 1


def _prune_empty(root: Path, *, dry_run: bool, stats: PurgeStats, keep_names: set[str]) -> None:
    if not root.is_dir():
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False, followlinks=False):
        base = Path(dirpath)
        if base.resolve() == root.resolve() or base.name in keep_names:
            continue
        if filenames or any((base / name).exists() for name in dirnames):
            continue
        if dry_run:
            stats.take_dir(root)
            continue
        try:
            base.rmdir()
            stats.take_dir(root)
        except OSError:
            stats.skipped += 1


def purge_artifact_root(root: Path, *, cutoff: datetime, dry_run: bool, stats: PurgeStats) -> None:
    """Drop dated evidence directories and loose files strictly older than cutoff."""
    if not root.is_dir() or root.name not in _ARTIFACT_DIR_NAMES:
        return
    cutoff_day = cutoff.date()
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        stay: list[str] = []
        for name in dirnames:
            child = base / name
            if child.is_symlink():
                modified = _mtime(child)
                if modified is not None and modified < cutoff:
                    stats.take(child, root, dry_run=dry_run)
                continue
            named = _named_day(name)
            if named is not None and named < cutoff_day:
                _remove_tree(child, anchor=root, dry_run=dry_run, stats=stats)
                continue
            stay.append(name)
        dirnames[:] = stay
        for name in filenames:
            path = base / name
            modified = _mtime(path)
            if modified is None or modified >= cutoff:
                continue
            stats.take(path, root, dry_run=dry_run)
    _prune_empty(root, dry_run=dry_run, stats=stats, keep_names=set())


def purge_media_root(
    root: Path,
    *,
    cutoff: datetime,
    live_codes: set[str],
    protected_variant_names: set[str],
    dry_run: bool,
    stats: PurgeStats,
) -> None:
    """Drop old photos that are not part of a live item."""
    if not root.is_dir() or root.name != "media":
        return
    root_resolved = root.resolve()
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        base = Path(dirpath)
        try:
            relative = base.resolve().relative_to(root_resolved)
        except ValueError:
            dirnames.clear()
            continue
        top = relative.parts[0] if relative.parts else ""
        if top in live_codes:
            dirnames.clear()
            continue
        in_variants = top == "variants"
        for name in filenames:
            path = base / name
            if in_variants and name in protected_variant_names:
                continue
            modified = _mtime(path)
            if modified is None or modified >= cutoff:
                continue
            stats.take(path, root, dry_run=dry_run, top=top or name)
    _prune_empty(root, dry_run=dry_run, stats=stats, keep_names={"variants", *live_codes})


def purge_backup_root(root: Path, *, cutoff: datetime, dry_run: bool, stats: PurgeStats) -> None:
    """Remove app snapshots named app_pre_YYYYMMDD whose day is before the cutoff."""
    if not root.is_dir() or root.name != "backups":
        return
    cutoff_day = cutoff.date()
    for child in list(root.iterdir()):
        match = _BACKUP_DIR.match(child.name)
        if match is None or child.is_symlink() or not child.is_dir():
            continue
        try:
            taken = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            continue
        if taken >= cutoff_day:
            continue
        if not dry_run and not os.access(root, os.W_OK | os.X_OK):
            stats.skipped += 1
            return
        _remove_tree(child, anchor=root, dry_run=dry_run, stats=stats)


def locate_stored_file(raw: str, bases: list[Path], media_roots: list[Path]) -> tuple[Path, Path, str] | None:
    """Return (path, media_root, top_dir) when the stored path is inside a media root."""
    path = Path(raw)
    candidates = [path] if path.is_absolute() else [base / path for base in bases]
    for candidate in candidates:
        if not candidate.exists() and not candidate.is_symlink():
            continue
        try:
            resolved = candidate.resolve(strict=False)
        except OSError:
            continue
        for media in media_roots:
            try:
                relative = resolved.relative_to(media.resolve())
            except ValueError:
                continue
            top = relative.parts[0] if len(relative.parts) > 1 else ""
            return candidate, media, top
    return None
