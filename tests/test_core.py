import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

from duplicate_file_finder import core
from duplicate_file_finder.cli import main
from duplicate_file_finder.core import (
    backup_duplicates,
    duplicate_removal_plan,
    file_hash,
    find_duplicates,
    partial_file_hash,
    reclaimable_bytes,
    remove_duplicates,
    select_keep_file,
)


class DuplicateFinderTests(unittest.TestCase):
    def test_file_hash_matches_identical_content(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("same content", encoding="utf-8")
            second.write_text("same content", encoding="utf-8")
            self.assertEqual(file_hash(first), file_hash(second))

    def test_partial_hash_only_uses_prefix(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.bin"
            second = root / "second.bin"
            first.write_bytes(b"a" * 64 + b"first")
            second.write_bytes(b"a" * 64 + b"second")
            self.assertEqual(partial_file_hash(first, chunk_size=64), partial_file_hash(second, chunk_size=64))
            self.assertNotEqual(file_hash(first), file_hash(second))

    def test_find_duplicates_groups_identical_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "nested" / "second.txt"
            different = root / "different.txt"
            second.parent.mkdir()
            first.write_text("duplicate", encoding="utf-8")
            second.write_text("duplicate", encoding="utf-8")
            different.write_text("different", encoding="utf-8")
            groups, scanned, skipped = find_duplicates(root)
            self.assertEqual(scanned, 3)
            self.assertEqual(skipped, 0)
            self.assertEqual(groups, [[first, second]])

    def test_same_size_and_prefix_is_not_enough(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.bin"
            second = root / "second.bin"
            prefix = b"shared prefix"
            first.write_bytes(prefix + b"A")
            second.write_bytes(prefix + b"B")
            groups, scanned, skipped = find_duplicates(root)
            self.assertEqual(groups, [])
            self.assertEqual(scanned, 2)
            self.assertEqual(skipped, 0)

    def test_small_files_are_still_exact_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.bin"
            second = root / "second.bin"
            first.write_bytes(b"small")
            second.write_bytes(b"small")
            groups, _, skipped = find_duplicates(root)
            self.assertEqual(groups, [[first, second]])
            self.assertEqual(skipped, 0)

    def test_unreadable_file_at_partial_hash_stage_keeps_other_duplicates(self) -> None:
        # Regression test: one file failing its partial hash used to
        # discard the whole same-size group, hiding real duplicates.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            bad = root / "bad.txt"
            for path in (first, second, bad):
                path.write_text("duplicate", encoding="utf-8")
            real_partial = core.partial_file_hash

            def flaky_partial(path, **kwargs):
                if path == bad:
                    raise OSError("simulated unreadable file")
                return real_partial(path, **kwargs)

            with mock.patch.object(core, "partial_file_hash", side_effect=flaky_partial):
                groups, scanned, skipped = find_duplicates(root)
            self.assertEqual(groups, [[first, second]])
            self.assertEqual(scanned, 3)
            self.assertEqual(skipped, 1)

    def test_unreadable_file_at_full_hash_stage_keeps_other_duplicates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            bad = root / "bad.txt"
            for path in (first, second, bad):
                path.write_bytes(b"d" * (core.PARTIAL_HASH_SIZE + 1))
            real_full = core.file_hash

            def flaky_full(path, **kwargs):
                if path == bad:
                    raise OSError("simulated unreadable file")
                return real_full(path, **kwargs)

            with mock.patch.object(core, "file_hash", side_effect=flaky_full):
                groups, scanned, skipped = find_duplicates(root)
            self.assertEqual(groups, [[first, second]])
            self.assertEqual(scanned, 3)
            self.assertEqual(skipped, 1)

    def test_same_root_twice_counts_each_file_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("duplicate", encoding="utf-8")
            second.write_text("duplicate", encoding="utf-8")
            groups, scanned, skipped = find_duplicates([root, root])
            self.assertEqual(groups, [[first, second]])
            self.assertEqual(scanned, 2)
            self.assertEqual(skipped, 0)

    def test_overlapping_nested_roots_count_each_file_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            nested = root / "nested"
            nested.mkdir()
            first = root / "first.txt"
            second = root / "second.txt"
            third = nested / "third.txt"
            for path in (first, second, third):
                path.write_text("duplicate", encoding="utf-8")
            groups, scanned, skipped = find_duplicates([root, nested])
            # Groups are sorted by path string, so nested/third.txt
            # sorts before second.txt.
            self.assertEqual(groups, [[first, third, second]])
            self.assertEqual(scanned, 3)
            self.assertEqual(skipped, 0)

    def test_same_root_spelled_differently_counts_each_file_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("duplicate", encoding="utf-8")
            second.write_text("duplicate", encoding="utf-8")
            (root / "nested").mkdir()
            respelled = root / "nested" / ".."
            groups, scanned, skipped = find_duplicates([root, respelled])
            self.assertEqual(groups, [[first, second]])
            self.assertEqual(scanned, 2)
            self.assertEqual(skipped, 0)

    def test_symlinks_are_skipped_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            link = root / "link.txt"
            first.write_text("same", encoding="utf-8")
            try:
                link.symlink_to(first)
            except (OSError, NotImplementedError):
                self.skipTest("symbolic links are not available")
            groups, scanned, skipped = find_duplicates(root)
            self.assertEqual(groups, [])
            self.assertEqual(scanned, 1)
            self.assertEqual(skipped, 0)

    def test_max_size_filter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "small.txt").write_text("same", encoding="utf-8")
            (root / "large.txt").write_text("same" * 100, encoding="utf-8")
            groups, scanned, skipped = find_duplicates(root, max_size=10)
            self.assertEqual(groups, [])
            self.assertEqual(scanned, 1)
            self.assertEqual(skipped, 0)

    def test_size_filters_include_exact_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "exact.txt").write_text("12345", encoding="utf-8")
            groups, scanned, skipped = find_duplicates(root, min_size=5, max_size=5)
            self.assertEqual(scanned, 1)
            self.assertEqual(skipped, 0)
            self.assertEqual(groups, [])
            _, scanned_below, _ = find_duplicates(root, min_size=6)
            self.assertEqual(scanned_below, 0)
            _, scanned_above, _ = find_duplicates(root, max_size=4)
            self.assertEqual(scanned_above, 0)

    def test_iter_files_yields_path_and_size_pairs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("12345", encoding="utf-8")
            second.write_text("1234567890", encoding="utf-8")
            found = dict(core.iter_files(root))
            self.assertEqual(found, {first: 5, second: 10})
            filtered = dict(core.iter_files(root, min_size=6))
            self.assertEqual(filtered, {second: 10})

    def test_explicit_workers_are_capped_at_32(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first.txt").write_text("same", encoding="utf-8")
            (root / "second.txt").write_text("same", encoding="utf-8")
            seen: dict = {}
            real_executor = core.ThreadPoolExecutor

            class RecordingExecutor:
                def __init__(self, **kwargs):
                    seen.update(kwargs)
                    self._real = real_executor(**kwargs)

                def __enter__(self):
                    return self._real.__enter__()

                def __exit__(self, *args):
                    return self._real.__exit__(*args)

                def map(self, *args, **kwargs):
                    return self._real.map(*args, **kwargs)

            with mock.patch.object(core, "ThreadPoolExecutor", RecordingExecutor):
                groups, _, _ = find_duplicates(root, workers=1000)
            self.assertEqual(len(groups), 1)
            self.assertEqual(seen["max_workers"], 32)

    def test_keep_strategy_selects_expected_copy(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oldest = root / "old.txt"
            newest = root / "new.txt"
            oldest.write_text("same", encoding="utf-8")
            newest.write_text("same", encoding="utf-8")
            self.assertEqual(select_keep_file([newest, oldest], "path"), newest)
            self.assertEqual(select_keep_file([oldest, newest], "oldest"), oldest)
            self.assertEqual(select_keep_file([oldest, newest], "newest"), newest)

    def test_remove_duplicates_keeps_oldest_survivor_when_oldest_is_gone(self) -> None:
        # Regression test: the keep file was picked by stat'ing every
        # member, so a member deleted after the scan crashed the whole
        # cleanup with an uncaught OSError.
        import os

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            oldest = root / "old.txt"
            middle = root / "mid.txt"
            newest = root / "new.txt"
            for path in (oldest, middle, newest):
                path.write_text("same", encoding="utf-8")
            os.utime(oldest, ns=(1_000_000_000, 1_000_000_000))
            os.utime(middle, ns=(2_000_000_000, 2_000_000_000))
            os.utime(newest, ns=(3_000_000_000, 3_000_000_000))
            oldest.unlink()
            removed, failed = remove_duplicates([[oldest, middle, newest]], keep="oldest")
            self.assertEqual(removed, [newest])
            self.assertEqual(failed, [])
            self.assertTrue(middle.exists())
            self.assertFalse(newest.exists())

    def test_remove_duplicates_ignores_redundant_file_deleted_before_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            second.unlink()
            removed, failed = remove_duplicates([[first, second]])
            self.assertEqual(removed, [])
            self.assertEqual(failed, [])
            self.assertTrue(first.exists())

    def test_removal_plan_skips_files_deleted_before_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            second.unlink()
            self.assertEqual(duplicate_removal_plan([[first, second]]), [])

    def test_select_keep_file_raises_when_group_is_gone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.txt"
            first.write_text("same", encoding="utf-8")
            first.unlink()
            with self.assertRaises(OSError):
                select_keep_file([first])

    def test_backup_skips_singleton_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "backup"
            only = root / "only.txt"
            only.write_text("same", encoding="utf-8")
            moved, failed = backup_duplicates([[only]], backup)
            self.assertEqual(moved, [])
            self.assertEqual(failed, [])
            self.assertTrue(only.exists())

    def test_reclaimable_bytes_keeps_one_file_per_group(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first = root / "first.bin"
            second = root / "second.bin"
            third = root / "third.bin"
            first.write_bytes(b"1234")
            second.write_bytes(b"1234")
            third.write_bytes(b"1234")
            self.assertEqual(reclaimable_bytes([[first, second, third]]), 8)

    def test_backup_requires_explicit_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "backup"
            (root / "first.txt").write_text("same", encoding="utf-8")
            (root / "second.txt").write_text("same", encoding="utf-8")
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--backup-dir", str(backup)]
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(), 0)
            finally:
                sys.argv = original
            self.assertTrue((root / "first.txt").exists())
            self.assertTrue((root / "second.txt").exists())

    def test_backup_moves_only_after_confirmation(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            backup = root / "backup"
            first = root / "first.txt"
            second = root / "second.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--backup-dir", str(backup), "--yes", "--keep", "path"]
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(), 0)
            finally:
                sys.argv = original
            self.assertTrue(first.exists())
            self.assertFalse(second.exists())
            self.assertTrue((backup / "second.txt").exists())

    def test_fail_if_duplicates_returns_nonzero(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "first.txt").write_text("same", encoding="utf-8")
            (root / "second.txt").write_text("same", encoding="utf-8")
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--fail-if-duplicates"]
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(), 1)
            finally:
                sys.argv = original

    def test_json_report_can_be_written_to_output(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "reports" / "scan.json"
            (root / "first.txt").write_text("same", encoding="utf-8")
            (root / "second.txt").write_text("same", encoding="utf-8")
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--json", "--output", str(output)]
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(), 0)
            finally:
                sys.argv = original
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["report_version"], 1)
            self.assertEqual(report["duplicate_group_count"], 1)
            self.assertTrue(report["duplicate_groups"][0]["verified_same_hash"])

    def test_output_alone_writes_json_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            (root / "first.txt").write_text("same", encoding="utf-8")
            (root / "second.txt").write_text("same", encoding="utf-8")
            stdout = StringIO()
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--output", str(output)]
                with redirect_stdout(stdout):
                    self.assertEqual(main(), 0)
            finally:
                sys.argv = original
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["duplicate_group_count"], 1)
            self.assertEqual(report["reclaimable_bytes"], 4)
            self.assertEqual(json.loads(stdout.getvalue())["duplicate_group_count"], 1)

    def test_output_alone_with_delete_writes_json_report(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "report.json"
            first, second = root / "first.txt", root / "second.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            original = sys.argv
            try:
                sys.argv = ["dupes", str(root), "--output", str(output), "--delete", "--yes"]
                with redirect_stdout(StringIO()):
                    self.assertEqual(main(), 0)
            finally:
                sys.argv = original
            report = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(report["removed_files"], [str(second)])
            self.assertFalse(second.exists())


if __name__ == "__main__":
    unittest.main()

class CoreValidationTests(unittest.TestCase):
    def test_invalid_bounds_raise_instead_of_silently_scanning_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaises(ValueError):
                find_duplicates(root, workers=0)
            with self.assertRaises(ValueError):
                find_duplicates(root, min_size=-1)
            with self.assertRaises(ValueError):
                find_duplicates(root, min_size=10, max_size=5)

class FileRootTests(unittest.TestCase):
    def test_individual_files_can_be_scan_roots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a.txt", root / "b.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            groups, scanned, skipped = find_duplicates([first, second])
            self.assertEqual(scanned, 2)
            self.assertEqual(groups, [[first, second]])

class SymlinkedDirectoryTests(unittest.TestCase):
    def test_follow_symlinks_enters_symlinked_directories(self) -> None:
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            real = root / "real"; real.mkdir()
            (real / "a.txt").write_text("same", encoding="utf-8")
            scan = root / "scan"; scan.mkdir()
            (scan / "b.txt").write_text("same", encoding="utf-8")
            try:
                os.symlink(real, scan / "link", target_is_directory=True)
            except (OSError, NotImplementedError):
                self.skipTest("symlinks unavailable")
            groups, scanned, _ = find_duplicates(scan, follow_symlinks=True)
            self.assertEqual(scanned, 2)
            self.assertEqual(len(groups), 1)
            groups, scanned, _ = find_duplicates(scan)
            self.assertEqual(scanned, 1)
            self.assertEqual(groups, [])

class SmallFileHashingTests(unittest.TestCase):
    def test_small_files_are_not_read_twice(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("a.txt", "b.txt"):
                (root / name).write_text("same", encoding="utf-8")
            with mock.patch.object(core, "file_hash", side_effect=AssertionError("full hash ran")):
                groups, _, skipped = find_duplicates(root)
            self.assertEqual(len(groups), 1)
            self.assertEqual(skipped, 0)

class ChangedDuringHashTests(unittest.TestCase):
    def test_file_growing_during_hash_is_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a.txt", root / "b.txt"
            first.write_text("same", encoding="utf-8")
            second.write_text("same", encoding="utf-8")
            real_partial = core.partial_file_hash
            def growing(path, **kwargs):
                digest = real_partial(path, **kwargs)
                if path == second:
                    with second.open("a", encoding="utf-8") as handle:
                        handle.write("more")
                return digest
            with mock.patch.object(core, "partial_file_hash", side_effect=growing):
                groups, _, skipped = find_duplicates(root)
            self.assertEqual(groups, [])
            self.assertEqual(skipped, 1)

class KeepAliasSafetyTests(unittest.TestCase):
    def test_alias_spelling_of_keep_file_is_never_removed(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "sub").mkdir()
            keep = root / "keep.txt"; keep.write_text("same", encoding="utf-8")
            alias = root / "sub" / ".." / "keep.txt"
            duplicate = root / "zduplicate.txt"; duplicate.write_text("same", encoding="utf-8")
            group = [alias, keep, duplicate]
            self.assertEqual(duplicate_removal_plan([group]), [duplicate])
            removed, failed = remove_duplicates([group])
            self.assertEqual(removed, [duplicate])
            self.assertEqual(failed, [])
            self.assertTrue(keep.exists())

class KeepTieBreakTests(unittest.TestCase):
    def test_equal_mtimes_pick_the_same_file_regardless_of_order(self) -> None:
        import os
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            first, second = root / "a.txt", root / "b.txt"
            for path in (first, second):
                path.write_text("same", encoding="utf-8")
                os.utime(path, ns=(1_000_000_000, 1_000_000_000))
            for strategy in ("oldest", "newest"):
                self.assertEqual(select_keep_file([second, first], strategy), first)
                self.assertEqual(select_keep_file([first, second], strategy), first)

class VanishedFailureTests(unittest.TestCase):
    def test_unreadable_keep_does_not_blame_vanished_members(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            keep = root / "a.txt"; keep.write_text("same", encoding="utf-8")
            present = root / "b.txt"; present.write_text("same", encoding="utf-8")
            gone = root / "c.txt"
            real_hash = core.file_hash
            def flaky(path, **kwargs):
                if path == keep:
                    raise OSError("simulated unreadable keep file")
                return real_hash(path, **kwargs)
            with mock.patch.object(core, "file_hash", side_effect=flaky):
                removed, failed = remove_duplicates([[keep, present, gone]])
            self.assertEqual(removed, [])
            self.assertEqual(failed, [present])
