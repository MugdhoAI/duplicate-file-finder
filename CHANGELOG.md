# Changelog

## 0.5.0

- `--ext` filters the scan by file extension, repeatable and case insensitive.
- Individual files can be scan roots, and `--follow-symlinks` now enters symlinked directories without looping on symlink cycles.
- The JSON report file and backup directory are kept out of the scan when they sit inside a scanned directory.
- Reports no longer crash when a file disappears between the scan and the report, and vanished files are not reported as failed removals.
- The keep file can never be treated as redundant through an alias spelling of its path, and oldest/newest keep ties break deterministically by path.
- Files that change size while being hashed are skipped instead of grouped by a stale size.
- Fractional byte sizes such as `--min-size 1.5` are rejected instead of truncated, large byte counts stay exact, and KiB/MiB/PB suffixes are accepted.
- Small files are no longer read twice: the partial hash already covers them.
- `--version` reports the real package version.

## 0.4.0

- Fixed the human report after `--delete --yes` and `--backup-dir --yes`: it now prints before the cleanup runs, so the reclaimable space reflects the files that were actually removed or moved instead of 0 bytes.
- Cleanup no longer crashes when a file disappears between the scan and the cleanup. The keep file is chosen from the members that still exist, and a redundant file that is already gone is skipped instead of reported as a failed removal.
- Each scanned file is now stat'ed once instead of once per scan stage.
- `--output` now implies `--json`, so `--output report.json` on its own prints the JSON report and writes the file.
- Explicit hashing worker counts are capped at 32, the same ceiling as the automatic default.

## 0.3.0

- Human readable sizes for `--min-size` and `--max-size`, such as `1MB`.
- `--summary-only` is honored in delete and backup previews.
- Atomic JSON report export, so an interrupted write leaves no partial report.
- Exit status 1 when a confirmed cleanup leaves files behind.
