"""Command-line interface for Duplicate File Finder."""

from __future__ import annotations

import argparse
from decimal import Decimal
import json
import os
import re
import tempfile
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .core import backup_duplicates, duplicate_removal_plan, file_hash, find_duplicates, remove_duplicates


REPORT_VERSION = 1


SIZE_SUFFIXES = {
    "B": 1,
    "KB": 1024, "KIB": 1024,
    "MB": 1024 ** 2, "MIB": 1024 ** 2,
    "GB": 1024 ** 3, "GIB": 1024 ** 3,
    "TB": 1024 ** 4, "TIB": 1024 ** 4,
    "PB": 1024 ** 5, "PIB": 1024 ** 5,
}
SIZE_PATTERN = re.compile(r"^(\d+(?:\.\d+)?)\s*([KMGTP]I?B|B)?$", re.IGNORECASE)


def parse_size(value: str) -> int:
    """Parse a byte count such as 2048, 512B, 1KB, or 1.5MB."""
    match = SIZE_PATTERN.match(value.strip())
    if match is None:
        raise argparse.ArgumentTypeError(
            f"invalid size: {value!r} (expected a number with an optional B, KB, MB, GB, TB, or PB suffix)"
        )
    amount, suffix = match.groups()
    # Decimal keeps large byte counts exact (float would round them)
    # and lets a fractional result be rejected instead of truncated:
    # --min-size 1.5 used to silently become 1 byte.
    result = Decimal(amount) * SIZE_SUFFIXES[(suffix or "B").upper()]
    if result != result.to_integral_value():
        raise argparse.ArgumentTypeError(
            f"invalid size: {value!r} (not a whole number of bytes)"
        )
    return int(result)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dupes",
        description="Find duplicate files by comparing their content.",
    )
    parser.add_argument("directories", nargs="+", type=Path, help="directories to scan recursively")
    parser.add_argument("--json", action="store_true", help="print results as machine-readable JSON")
    parser.add_argument("--output", type=Path, metavar="FILE", help="write the JSON report atomically to FILE (implies --json)")
    parser.add_argument("--summary-only", action="store_true", help="print only the scan summary")
    parser.add_argument("--fail-if-duplicates", action="store_true", help="exit with status 1 when duplicates are found")
    parser.add_argument("--min-size", type=parse_size, default=0, metavar="BYTES", help="ignore files smaller than BYTES (suffixes B, KB, MB, GB, TB allowed)")
    parser.add_argument("--max-size", type=parse_size, metavar="BYTES", help="ignore files larger than BYTES (suffixes B, KB, MB, GB, TB allowed)")
    parser.add_argument("--exclude", action="append", type=Path, default=[], metavar="PATH", help="exclude PATH and its descendants; repeatable")
    parser.add_argument("--no-hidden", action="store_true", help="skip hidden files and directories")
    parser.add_argument("--ext", action="append", default=[], metavar="EXT", help="only scan files with this extension, such as jpg; repeatable")
    parser.add_argument("--follow-symlinks", action="store_true", help="include symlinked files in scans; disabled by default")
    parser.add_argument("--workers", type=int, metavar="N", help="number of hashing workers; default is automatic")
    parser.add_argument("--version", action="version", version=f"%(prog)s {package_version()}")
    parser.add_argument("--keep", choices=("path", "oldest", "newest"), default="path", help="which duplicate to preserve")
    parser.add_argument("--backup-dir", type=Path, metavar="DIR", help="preview moving redundant files to DIR; requires --yes to apply")
    parser.add_argument("--delete", action="store_true", help="preview redundant files; requires --yes to actually delete")
    parser.add_argument("--yes", action="store_true", help="confirm deletion or backup moves")
    return parser


def package_version() -> str:
    try:
        return version("duplicate-file-finder")
    except PackageNotFoundError:
        from . import __version__
        return __version__


def format_size(size: int) -> str:
    units = ("B", "KB", "MB", "GB", "TB", "PB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _present_group(group: list[Path]) -> list[tuple[Path, int]]:
    """(path, size) for members that still exist; files can vanish
    between the scan and the report, and that must not crash it."""
    present = []
    for path in group:
        try:
            present.append((path, path.stat().st_size))
        except OSError:
            continue
    return present


def build_report(roots: list[Path], groups: list[list[Path]], scanned: int, skipped: int) -> dict:
    duplicate_groups = []
    for group in groups:
        present = _present_group(group)
        if len(present) < 2:
            continue
        size = present[0][1]
        entries = []
        for path, _ in present:
            try:
                entries.append({"path": str(path), "sha256": file_hash(path)})
            except OSError:
                continue
        if len(entries) < 2:
            continue
        duplicate_groups.append(
            {
                "size": size,
                "sha256": entries[0]["sha256"],
                "verified_same_hash": len({entry["sha256"] for entry in entries}) == 1,
                "files": entries,
                "reclaimable_bytes": size * (len(entries) - 1),
            }
        )
    return {
        "report_version": REPORT_VERSION,
        "directories": [str(root) for root in roots],
        "scanned": scanned,
        "skipped": skipped,
        "duplicate_group_count": len(duplicate_groups),
        "reclaimable_bytes": sum(group["reclaimable_bytes"] for group in duplicate_groups),
        "duplicate_groups": duplicate_groups,
    }


def write_json_atomic(report: dict, output: Path) -> None:
    """Write a JSON report without leaving a partial destination on failure."""
    output.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".tmp", dir=output.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            json.dump(report, file, indent=2)
            file.write("\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, output)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


def print_human_report(groups: list[list[Path]], scanned: int, skipped: int, summary_only: bool) -> None:
    if not summary_only:
        if groups:
            print("Duplicate files\n")
            for index, group in enumerate(groups, start=1):
                present = _present_group(group)
                if not present:
                    continue
                size = present[0][1]
                print(f"Group {index} ({len(present)} files, {format_size(size * (len(present) - 1))} reclaimable)")
                for path, _ in present:
                    print(f"  {path}")
                print()
        else:
            print("No duplicate files found.\n")
    print(f"Scanned {scanned} files and found {len(groups)} duplicate group{'s' if len(groups) != 1 else ''}.")
    reclaimable = sum(
        present[0][1] * (len(present) - 1)
        for present in (_present_group(group) for group in groups)
        if len(present) > 1
    )
    print(f"Potentially reclaimable space: {format_size(reclaimable)}")
    if skipped:
        print(f"Skipped {skipped} files that could not be accessed.")


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()

    for root in args.directories:
        if not root.exists():
            parser.error(f"directory does not exist: {root}")
        if not root.is_dir():
            parser.error(f"not a directory: {root}")
    if args.min_size < 0:
        parser.error("--min-size must be >= 0")
    if args.max_size is not None and args.max_size < 0:
        parser.error("--max-size must be >= 0")
    if args.max_size is not None and args.max_size < args.min_size:
        parser.error("--max-size must be >= --min-size")
    if args.workers is not None and args.workers < 1:
        parser.error("--workers must be >= 1")
    if args.yes and not args.delete and args.backup_dir is None:
        parser.error("--yes requires --delete or --backup-dir")
    if args.backup_dir is not None and args.delete:
        parser.error("--backup-dir cannot be combined with --delete")
    if args.output is not None:
        args.json = True

    # The report file and backup directory are outputs of this run:
    # scanning them would count a previous report as a duplicate
    # candidate and could plan moves out of the backup folder itself.
    auto_exclude = list(args.exclude)
    if args.output is not None:
        auto_exclude.append(args.output)
    if args.backup_dir is not None:
        auto_exclude.append(args.backup_dir)
    groups, scanned, skipped = find_duplicates(
        args.directories,
        min_size=args.min_size,
        max_size=args.max_size,
        include_hidden=not args.no_hidden,
        exclude=auto_exclude,
        workers=args.workers,
        follow_symlinks=args.follow_symlinks,
        extensions=args.ext,
    )

    report = build_report(args.directories, groups, scanned, skipped) if (args.json or args.output) else None

    if args.backup_dir is not None:
        plan = duplicate_removal_plan(groups, args.keep)
        moved: list[Path] = []
        failed: list[Path] = []
        if args.json:
            if args.yes and plan:
                moved, failed = backup_duplicates(groups, args.backup_dir, args.keep)
            report["planned_backups"] = [str(path) for path in plan]
            if args.yes:
                report["moved_files"] = [str(path) for path in moved]
                report["failed_moves"] = [str(path) for path in failed]
            if args.output:
                write_json_atomic(report, args.output)
            print(json.dumps(report, indent=2))
        else:
            # Print the scan report before moving anything: once the
            # redundant files are gone, their sizes can no longer be
            # stat'ed, so a report printed after the move would claim
            # 0 bytes reclaimable.
            print_human_report(groups, scanned, skipped, summary_only=args.summary_only)
            print(f"\nBackup plan -> {args.backup_dir}")
            for path in plan:
                print(f"  MOVE {path}")
            if not plan:
                print("  Nothing to move.")
            elif not args.yes:
                print("\nDry run only. Re-run with --backup-dir --yes to move these files.")
            else:
                moved, failed = backup_duplicates(groups, args.backup_dir, args.keep)
                print(f"\nMoved {len(moved)} files to backup.")
                if failed:
                    print(f"Failed to move {len(failed)} files.")
            if args.output:
                write_json_atomic(report, args.output)
        return 1 if (failed or (args.fail_if_duplicates and groups)) else 0

    if args.delete:
        plan = duplicate_removal_plan(groups, args.keep)
        removed: list[Path] = []
        failed: list[Path] = []
        if args.json:
            if args.yes and plan:
                removed, failed = remove_duplicates(groups, args.keep)
            report["planned_removals"] = [str(path) for path in plan]
            if args.yes:
                report["removed_files"] = [str(path) for path in removed]
                report["failed_removals"] = [str(path) for path in failed]
            if args.output:
                write_json_atomic(report, args.output)
            print(json.dumps(report, indent=2))
        else:
            # Print the scan report before removing anything: once the
            # redundant files are gone, their sizes can no longer be
            # stat'ed, so a report printed after the cleanup would claim
            # 0 bytes reclaimable.
            print_human_report(groups, scanned, skipped, summary_only=args.summary_only)
            print("\nCleanup plan (one file preserved per group):")
            for path in plan:
                print(f"  REMOVE {path}")
            if not plan:
                print("  Nothing to remove.")
            elif not args.yes:
                print("\nDry run only. Re-run with --delete --yes to remove these files.")
            else:
                removed, failed = remove_duplicates(groups, args.keep)
                print(f"\nRemoved {len(removed)} files.")
                if failed:
                    print(f"Failed to remove {len(failed)} files.")
            if args.output:
                write_json_atomic(report, args.output)
        return 1 if (failed or (args.fail_if_duplicates and groups)) else 0

    if args.output:
        write_json_atomic(report, args.output)
    if args.json:
        print(json.dumps(report, indent=2))
    elif args.output is None:
        print_human_report(groups, scanned, skipped, args.summary_only)

    return 1 if args.fail_if_duplicates and groups else 0
