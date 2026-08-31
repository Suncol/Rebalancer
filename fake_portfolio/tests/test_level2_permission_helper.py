import errno
import importlib.util
import os
import resource
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock


REPO_ROOT = Path(__file__).resolve().parents[2]
HELPER_PATH = (
    REPO_ROOT
    / "fake_portfolio"
    / "deploy"
    / "cron"
    / "level2_permission_helper.py"
)
SPEC = importlib.util.spec_from_file_location("tested_level2_permission_helper", HELPER_PATH)
assert SPEC is not None and SPEC.loader is not None
helper = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = helper
SPEC.loader.exec_module(helper)


class Level2PermissionHelperTests(unittest.TestCase):
    def _tree(self, directory: str) -> tuple[Path, Path]:
        home = Path(directory) / "home"
        date_root = home / "level2_his" / "20260811"
        date_root.mkdir(parents=True)
        return home, date_root

    def test_preflight_recursively_changes_only_real_entries(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home, date_root = self._tree(directory)
            symbol_root = date_root / "000001.SZ"
            symbol_root.mkdir()
            events = symbol_root / "events.parquet"
            events.write_bytes(b"test")
            outside = Path(directory) / "outside.parquet"
            outside.write_bytes(b"outside")
            outside.chmod(0o600)
            (symbol_root / "external-link").symlink_to(outside)
            for path in (date_root, symbol_root, events):
                path.chmod(0o700 if path.is_dir() else 0o600)

            result = helper.prepare_permissions(
                "20260811",
                trusted_home=home,
            )

            self.assertEqual(result["date_root"], str(date_root))
            self.assertEqual(result["mode"], "0777")
            self.assertEqual(result["entries_scanned"], 4)
            self.assertEqual(result["entries_changed"], 3)
            self.assertEqual(result["symlinks_skipped"], 1)
            self.assertGreaterEqual(
                result["nofile_soft_limit"],
                helper.REQUIRED_NOFILE_SOFT_LIMIT,
            )
            self.assertGreaterEqual(
                result["nofile_hard_limit"],
                helper.REQUIRED_NOFILE_SOFT_LIMIT,
            )
            self.assertEqual(
                result["nofile_required"],
                helper.REQUIRED_NOFILE_SOFT_LIMIT,
            )
            self.assertIsInstance(result["nofile_soft_limit_raised"], bool)
            for path in (date_root, symbol_root, events):
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o777)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o600)

    def test_nofile_capacity_raises_soft_limit_to_pinned_tree_requirement(self) -> None:
        required = helper.REQUIRED_NOFILE_SOFT_LIMIT
        hard = required + 1000
        with mock.patch.object(
            helper.resource,
            "getrlimit",
            side_effect=[(1024, hard), (required, hard)],
        ), mock.patch.object(helper.resource, "setrlimit") as setrlimit:
            self.assertEqual(
                helper._ensure_nofile_capacity(),
                (required, hard, True),
            )

        setrlimit.assert_called_once_with(
            resource.RLIMIT_NOFILE,
            (required, hard),
        )

    def test_nofile_capacity_rejects_low_hard_limit_before_traversal(self) -> None:
        required = helper.REQUIRED_NOFILE_SOFT_LIMIT
        with mock.patch.object(
            helper.resource,
            "getrlimit",
            return_value=(1024, required - 1),
        ), mock.patch.object(helper.resource, "setrlimit") as setrlimit:
            with self.assertRaisesRegex(
                helper.PreflightError,
                rf"soft=1024 hard={required - 1} required={required}",
            ):
                helper._ensure_nofile_capacity()

        setrlimit.assert_not_called()

    def test_mount_identity_error_preserves_errno_details(self) -> None:
        error = OSError(errno.EMFILE, os.strerror(errno.EMFILE))
        with mock.patch("builtins.open", side_effect=error):
            with self.assertRaisesRegex(
                helper.PreflightError,
                r"pinned fd 1023: errno=24 \(EMFILE\)",
            ):
                helper._mount_id(1023)

    def test_preflight_rejects_date_symlink_without_changing_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            level2_root = home / "level2_his"
            level2_root.mkdir(parents=True)
            outside = Path(directory) / "outside"
            outside.mkdir()
            outside.chmod(0o700)
            (level2_root / "20260811").symlink_to(
                outside, target_is_directory=True
            )

            with self.assertRaisesRegex(helper.PreflightError, "without following links"):
                helper.prepare_permissions("20260811", trusted_home=home)
            self.assertEqual(stat.S_IMODE(outside.stat().st_mode), 0o700)

    def test_preflight_rejects_multiply_linked_file_before_any_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home, date_root = self._tree(directory)
            date_root.chmod(0o700)
            events = date_root / "events.parquet"
            events.write_bytes(b"test")
            events.chmod(0o600)
            os.link(events, Path(directory) / "outside-hard-link")

            with self.assertRaisesRegex(helper.PreflightError, "multiply linked"):
                helper.prepare_permissions("20260811", trusted_home=home)
            self.assertEqual(stat.S_IMODE(date_root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(events.stat().st_mode), 0o600)

    def test_preflight_rejects_filesystem_boundary_before_any_chmod(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home, date_root = self._tree(directory)
            events = date_root / "events.parquet"
            events.write_bytes(b"test")
            date_root.chmod(0o700)
            events.chmod(0o600)
            real_mount_id = helper._mount_id

            def cross_mount(fd: int) -> int:
                target = os.readlink(f"/proc/self/fd/{fd}")
                if target.endswith("events.parquet"):
                    return real_mount_id(fd) + 1
                return real_mount_id(fd)

            with mock.patch.object(helper, "_mount_id", side_effect=cross_mount):
                with self.assertRaisesRegex(helper.PreflightError, "filesystem boundary"):
                    helper.prepare_permissions("20260811", trusted_home=home)
            self.assertEqual(stat.S_IMODE(date_root.stat().st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(events.stat().st_mode), 0o600)

    def test_preflight_rejects_invalid_dates(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            home = Path(directory) / "home"
            home.mkdir()
            for trade_date in ("../20260811", "20260230", "2026-08-11"):
                with self.subTest(trade_date=trade_date):
                    with self.assertRaises(ValueError):
                        helper.prepare_permissions(trade_date, trusted_home=home)

    def test_cli_requires_root(self) -> None:
        with mock.patch.object(helper.os, "geteuid", return_value=1000):
            self.assertEqual(helper.main(["20260811"]), 77)


if __name__ == "__main__":
    unittest.main()
