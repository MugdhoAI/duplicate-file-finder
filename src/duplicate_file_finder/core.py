"""Core duplicate-file detection logic."""

from __future__ import annotations

import hashlib
import os
import shutil
from concurrent.futures import ThreadPoolExecutor
from collections import defaultdict
from pathlib import Path
from typing import Iterable

CHUNK_SIZE = 1024 * 1024
PARTIAL_HASH_SIZE = 64 * 1024


def iter_files(
    root: Path,
    *,
    min_size: int = 0,
    max_size: int | None = None,
    include_hidden: bool = True,
    exclude: Iterable[Path] = (),
    follow_symlinks: bool = False,
    extensions: Iterable[str] = (),
) -> Iterable[tuple[Path, int]]:
    """Yield (path, size) pairs for regular files below root.

    Inaccessible entries are skipped. The size comes from the same
    stat call that applies the size filters, so callers do not need to
    stat each file a second time.
    """
    excluded = {path.resolve() for path in exclude}
    wanted = {ext.lower().lstrip(".") for ext in extensions}
    # A root may be a single file, not only a directory: scanning it
    # used to yield nothing, silently reporting zero files.
    candidates = [root] if root.is_file() or root.is_symlink() else None
    try:
        for path in candidates if candidates is not None else _walk(root, follow_symlinks):
            try:
                if not follow_symlinks and path.is_symlink():
                    continue
                resolved = path.resolve()
                if any(resolved == item or item in resolved.parents for item in excluded):
                    continue
                if not include_hidden and path != root and any(
                    part.startswith(".") for part in path.relative_to(root).parts
                ):
                    continue
                if wanted and path.suffix.lower().lstrip(".") not in wanted:
                    continue
                if not path.is_file():
                    continue
                size = path.stat().st_size
                if min_size <= size and (max_size is None or size <= max_size):
                    yield path, size
            except OSError:
                continue
    except OSError:
        return


def _walk(root: Path, follow_symlinks: bool) -> Iterable[Path]:
    """Yield every entry below root, optionally entering symlinked dirs.

    Path.rglob never descends into a symlinked directory, so
    --follow-symlinks used to include symlinked files but silently
    miss everything under a symlinked folder. Directory identity is
    tracked so a symlink cycle cannot loop forever.
    """
    visited: set[tuple[int, int]] = set()
    for dirpath, dirnames, filenames in os.walk(root, followlinks=follow_symlinks):
        if follow_symlinks:
            kept = []
            for name in dirnames:
                try:
                    stat = os.stat(Path(dirpath) / name)
                except OSError:
                    continue
                identity = (stat.st_dev, stat.st_ino)
                if identity not in visited:
                    visited.add(identity)
                    kept.append(name)
            dirnames[:] = kept
        for name in dirnames + filenames:
            yield Path(dirpath) / name


def _hash_stream(file, *, limit: int | None = None, chunk_size: int = CHUNK_SIZE) -> str:
    digest = hashlib.sha256()
    remaining = limit
    while True:
        read_size = chunk_size if remaining is None else min(chunk_size, remaining)
        if read_size == 0:
            break
        chunk = file.read(read_size)
        if not chunk:
            break
        digest.update(chunk)
        if remaining is not None:
            remaining -= len(chunk)
    return digest.hexdigest()


def file_hash(path: Path, chunk_size: int = CHUNK_SIZE) -> str:
    """Return the SHA-256 digest of a file."""
    with path.open("rb") as file:
        return _hash_stream(file, chunk_size=chunk_size)


def partial_file_hash(path: Path, chunk_size: int = PARTIAL_HASH_SIZE) -> str:
    """Return a SHA-256 digest of the first part of a file."""
    with path.open("rb") as file:
        return _hash_stream(file, limit=chunk_size, chunk_size=chunk_size)


def _normalize_roots(root: Path | Iterable[Path]) -> list[Path]:
    if isinstance(root, Path):
        return [root]
    return list(root)


def find_duplicates(
    root: Path | Iterable[Path],
    *,
    min_size: int = 0,
    max_size: int | None = None,
    include_hidden: bool = True,
    exclude: Iterable[Path] = (),
    workers: int | None = None,
    follow_symlinks: bool = False,
    extensions: Iterable[str] = (),
) -> tuple[list[list[Path]], int, int]:
    """Find exact duplicate files using staged hashing and safe file selection."""
    if workers is not None and workers < 1:
        raise ValueError("workers must be >= 1")
    if min_size < 0:
        raise ValueError("min_size must be >= 0")
    if max_size is not None and max_size < min_size:
        raise ValueError("max_size must be >= min_size")
    roots = _normalize_roots(root)
    by_size: dict[int, list[Path]] = defaultdict(list)
    scanned = 0
    skipped = 0
    seen: set[str] = set()

    for current_root in roots:
        for path, size in iter_files(
            current_root,
            min_size=min_size,
            max_size=max_size,
            include_hidden=include_hidden,
            exclude=exclude,
            follow_symlinks=follow_symlinks,
            extensions=extensions,
        ):
            # Overlapping roots (the same directory twice, a directory
            # plus one of its subdirectories, or the same directory
            # spelled differently) yield the same file more than once.
            # Count and hash each distinct path only once, otherwise the
            # scanned count is inflated and the file is hashed again for
            # every extra occurrence. The key is the normalized absolute
            # path without symlink resolution, so distinct symlink or
            # hard link entries keep their existing scanned semantics.
            # The size comes from iter_files, so each file is stat'ed
            # once instead of once per scan stage.
            key = os.path.normcase(os.path.abspath(path))
            if key in seen:
                continue
            seen.add(key)
            by_size[size].append(path)
            scanned += 1

    def hash_candidates(
        paths: list[Path], hasher, expected_size: int
    ) -> tuple[list[tuple[Path, str]], int]:
        """Hash every candidate, tolerating per-file failures.

        A file that cannot be read (permissions, or deleted between the
        scan and the hashing) must not discard the whole group: the
        remaining files can still be duplicates of each other. Returns
        the successful (path, digest) pairs and the failure count.
        """
        def safe_hash(path: Path) -> tuple[Path, str] | None:
            try:
                digest = hasher(path)
                # A file rewritten during hashing no longer matches
                # the size it was grouped by; trusting its digest
                # could group different contents or miss real ones.
                if path.stat().st_size != expected_size:
                    return None
                return path, digest
            except OSError:
                return None

        # An explicit worker count is capped at 32, the same ceiling as
        # the automatic default: hashing is IO bound, so a large
        # --workers value would otherwise spawn a thread per worker
        # for no benefit.
        if workers is None:
            max_workers = min(32, (os.cpu_count() or 1) + 4)
        else:
            max_workers = min(workers, 32)
        if max_workers <= 1 or len(paths) == 1:
            outcomes = [safe_hash(path) for path in paths]
        else:
            with ThreadPoolExecutor(max_workers=max_workers) as executor:
                outcomes = list(executor.map(safe_hash, paths))
        results = [outcome for outcome in outcomes if outcome is not None]
        return results, len(outcomes) - len(results)

    by_partial_hash: dict[tuple[int, str], list[Path]] = defaultdict(list)
    for size, paths in by_size.items():
        if len(paths) < 2:
            continue
        hashed, failures = hash_candidates(paths, partial_file_hash, size)
        skipped += failures
        for path, digest in hashed:
            by_partial_hash[(size, digest)].append(path)

    by_hash: dict[str, list[Path]] = defaultdict(list)
    for (size, partial_digest), paths in by_partial_hash.items():
        if len(paths) < 2:
            continue
        if size <= PARTIAL_HASH_SIZE:
            # The partial hash already covered the whole file, so it
            # is the full digest; reading every small file a second
            # time only doubles the IO for the common case.
            by_hash[partial_digest].extend(paths)
            continue
        hashed, failures = hash_candidates(paths, file_hash, size)
        skipped += failures
        for path, digest in hashed:
            by_hash[digest].append(path)

    duplicates: list[list[Path]] = []
    for paths in by_hash.values():
        unique_files: dict[tuple[int, int], Path] = {}
        for path in paths:
            try:
                stat = path.stat()
            except OSError:
                continue
            unique_files.setdefault((stat.st_dev, stat.st_ino), path)
        if len(unique_files) > 1:
            duplicates.append(sorted(unique_files.values(), key=lambda item: str(item)))

    duplicates.sort(key=lambda group: str(group[0]))
    return duplicates, scanned, skipped


def reclaimable_bytes(groups: list[list[Path]]) -> int:
    """Return bytes that could be reclaimed by keeping one file per group."""
    total = 0
    for group in groups:
        for path in group[1:]:
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def _present_members(group: list[Path]) -> list[tuple[Path, os.stat_result]]:
    """Return (path, stat) pairs for group members that still exist.

    A file can disappear between the scan and the cleanup, so the
    members are rechecked here instead of trusting the scan.
    """
    present = []
    for path in group:
        try:
            present.append((path, path.stat()))
        except OSError:
            continue
    return present


def select_keep_file(group: list[Path], strategy: str = "path") -> Path:
    """Select the file to preserve from a duplicate group.

    Only files that still exist are considered: a member that vanished
    after the scan must not crash the cleanup or be picked as the file
    to keep. Raises OSError when every member of the group is gone.
    """
    present = _present_members(group)
    if not present:
        raise OSError("all files in the duplicate group are gone")
    if strategy == "oldest":
        return min(present, key=lambda item: (item[1].st_mtime_ns, str(item[0])))[0]
    if strategy == "newest":
        newest = max(item[1].st_mtime_ns for item in present)
        return min((path for path, stat in present if stat.st_mtime_ns == newest), key=str)
    if strategy == "path":
        return min((path for path, _ in present), key=lambda path: str(path))
    raise ValueError(f"unknown keep strategy: {strategy}")


def _is_same_file(first: Path, second: Path) -> bool:
    """True when two paths name the same file, however spelled."""
    if first == second:
        return True
    try:
        return os.path.samefile(first, second)
    except OSError:
        return False


def duplicate_removal_plan(groups: list[list[Path]], keep: str = "path") -> list[Path]:
    """Return redundant paths using an explicit keep strategy.

    Members that disappeared after the scan are left out of the plan:
    there is nothing left to remove, and listing them would promise a
    cleanup that cannot happen. A group with no surviving members
    contributes nothing to the plan.
    """
    plan = []
    for group in groups:
        try:
            keep_path = select_keep_file(group, keep)
        except OSError:
            continue
        plan.extend(path for path, _ in _present_members(group) if not _is_same_file(path, keep_path))
    return plan


def remove_duplicates(groups: list[list[Path]], keep: str = "path") -> tuple[list[Path], list[Path]]:
    """Remove redundant files after rechecking size and full hash."""
    removed: list[Path] = []
    failed: list[Path] = []
    for group in groups:
        if len(group) < 2:
            continue
        try:
            keep_path = select_keep_file(group, keep)
        except OSError:
            continue
        try:
            keep_stat = keep_path.stat()
            keep_hash = file_hash(keep_path)
        except OSError:
            failed.extend(path for path, _ in _present_members(group) if not _is_same_file(path, keep_path))
            continue
        for path in group:
            if _is_same_file(path, keep_path):
                continue
            try:
                stat = path.stat()
                if stat.st_size != keep_stat.st_size or file_hash(path) != keep_hash:
                    failed.append(path)
                    continue
                path.unlink()
                removed.append(path)
            except FileNotFoundError:
                continue
            except OSError:
                failed.append(path)
    return removed, failed


def backup_duplicates(
    groups: list[list[Path]], backup_dir: Path, keep: str = "path"
) -> tuple[list[Path], list[Path]]:
    """Move redundant files to a backup directory after verification."""
    moved: list[Path] = []
    failed: list[Path] = []
    backup_dir.mkdir(parents=True, exist_ok=True)
    for group in groups:
        if len(group) < 2:
            continue
        try:
            keep_path = select_keep_file(group, keep)
        except OSError:
            continue
        try:
            keep_stat = keep_path.stat()
            keep_hash = file_hash(keep_path)
        except OSError:
            failed.extend(path for path, _ in _present_members(group) if not _is_same_file(path, keep_path))
            continue
        for path in group:
            if _is_same_file(path, keep_path):
                continue
            try:
                stat = path.stat()
                if stat.st_size != keep_stat.st_size or file_hash(path) != keep_hash:
                    failed.append(path)
                    continue
                destination = backup_dir / path.name
                counter = 1
                while destination.exists():
                    destination = backup_dir / f"{path.stem}.{counter}{path.suffix}"
                    counter += 1
                shutil.move(str(path), destination)
                moved.append(path)
            except FileNotFoundError:
                continue
            except OSError:
                failed.append(path)
    return moved, failed
