import importlib.util
import json
import os
import resource
import stat
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = (
    REPO_ROOT / "fake_portfolio" / "deploy" / "cron" / "run_eod_event.py"
)
HELPER_PATH = RUNNER_PATH.with_name("level2_permission_helper.py")
SPEC = importlib.util.spec_from_file_location("run_eod_event", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
cron_runner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cron_runner
SPEC.loader.exec_module(cron_runner)
HELPER_SPEC = importlib.util.spec_from_file_location(
    "level2_permission_helper", HELPER_PATH
)
assert HELPER_SPEC is not None and HELPER_SPEC.loader is not None
permission_helper = importlib.util.module_from_spec(HELPER_SPEC)
sys.modules[HELPER_SPEC.name] = permission_helper
HELPER_SPEC.loader.exec_module(permission_helper)


class FakePortfolioEodCronTests(unittest.TestCase):
    def _permission_result(self, trade_date: str = "20260811") -> dict[str, object]:
        return {
            "schema_version": 1,
            "trade_date": trade_date,
            "date_root": f"/home/level2_his/{trade_date}",
            "mode": "0777",
            "pinned_device": 10,
            "pinned_inode": 20,
            "entries_scanned": 30,
            "entries_changed": 29,
            "symlinks_skipped": 1,
            "nofile_soft_limit": cron_runner.REQUIRED_NOFILE_SOFT_LIMIT,
            "nofile_hard_limit": cron_runner.REQUIRED_NOFILE_SOFT_LIMIT + 1000,
            "nofile_required": cron_runner.REQUIRED_NOFILE_SOFT_LIMIT,
            "nofile_soft_limit_raised": False,
        }

    def test_command_uses_auto_mode_and_explicit_config(self) -> None:
        command = cron_runner._accounting_command("20260811")
        self.assertEqual(
            command,
            [
                str(cron_runner.PYTHON),
                "-m",
                "fake_portfolio.run_eod",
                "--config",
                "fake_portfolio/config.json",
                "--trade-date",
                "20260811",
                "--mode",
                "auto",
            ],
        )

    def test_production_bootstrap_window_runs_until_1130(self) -> None:
        config = cron_runner.load_fake_portfolio_config(cron_runner.CONFIG)
        self.assertEqual(config.bootstrap_start_ms, (9 * 60 + 30) * 60 * 1000)
        self.assertEqual(config.bootstrap_target_ms, (11 * 60 + 30) * 60 * 1000)

    def test_event_time_allows_exactly_2030_but_not_earlier(self) -> None:
        zone = ZoneInfo("Asia/Shanghai")
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._validate_event_time(
                datetime(2026, 8, 11, 20, 29, 59, tzinfo=zone)
            )
        cron_runner._validate_event_time(
            datetime(2026, 8, 11, 20, 30, 0, tzinfo=zone)
        )

    def test_trade_context_uses_xshg_calendar(self) -> None:
        zone = ZoneInfo("Asia/Shanghai")
        self.assertEqual(
            cron_runner._trade_context(
                datetime(2026, 8, 11, 20, 30, tzinfo=zone)
            ),
            ("20260811", "20260810"),
        )
        self.assertEqual(
            cron_runner._trade_context(
                datetime(2026, 8, 15, 20, 30, tzinfo=zone)
            ),
            (None, None),
        )

    def test_level2_readiness_accepts_date_directory_without_manifest(self) -> None:
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = SimpleNamespace(level2=SimpleNamespace(root=root))
            with self.assertRaises(cron_runner.BlockedError):
                cron_runner._validate_level2_readiness(
                    config, "20260811", logger
                )

            date_root = root / "20260811"
            date_root.mkdir()
            with mock.patch.object(os, "access", return_value=False):
                with self.assertRaises(PermissionError):
                    cron_runner._validate_level2_readiness(
                        config, "20260811", logger
                    )
            cron_runner._validate_level2_readiness(
                config, "20260811", logger
            )

    def test_target_readiness_does_not_read_level2(self) -> None:
        logger = mock.Mock()
        chain = SimpleNamespace(
            mode="intraday",
            transitions=(object(),) * 5,
            previous_trade_date="20260810",
        )
        config = SimpleNamespace(
            level2=SimpleNamespace(root=Path("/not/read")),
            data_root=Path("/account/not/read"),
        )
        previous_cost = SimpleNamespace(
            source="legacy_history_replay", states={"000001.SZ": object()}
        )
        with mock.patch.object(
            cron_runner, "build_target_chain", return_value=chain
        ) as build, mock.patch.object(
            cron_runner,
            "load_previous_cost_basis",
            return_value=previous_cost,
        ) as load_cost, mock.patch.object(
            Path, "is_dir", side_effect=AssertionError("Level 2 read before chmod")
        ):
            cron_runner._validate_target_readiness(
                config, "20260811", logger
            )
        build.assert_called_once_with(config, "20260811", requested_mode="auto")
        load_cost.assert_called_once_with(config.data_root, "20260810")

    def test_level2_target_rejects_invalid_date_or_untrusted_root(self) -> None:
        trusted = cron_runner.TRUSTED_LEVEL2_ROOT
        config = SimpleNamespace(level2=SimpleNamespace(root=trusted))
        self.assertEqual(
            cron_runner._validated_level2_target(config, "20260811"),
            trusted / "20260811",
        )
        with self.assertRaisesRegex(ValueError, "YYYYMMDD"):
            cron_runner._validated_level2_target(config, "../20260811")
        with self.assertRaisesRegex(ValueError, "valid date"):
            cron_runner._validated_level2_target(config, "20260230")

        outside_config = SimpleNamespace(
            level2=SimpleNamespace(root=Path("/tmp/not-level2"))
        )
        with self.assertRaisesRegex(ValueError, "trusted permission boundary"):
            cron_runner._validated_level2_target(
                outside_config, "20260811"
            )

    def test_runner_and_helper_share_nofile_contract(self) -> None:
        self.assertEqual(
            cron_runner.REQUIRED_NOFILE_SOFT_LIMIT,
            permission_helper.REQUIRED_NOFILE_SOFT_LIMIT,
        )

    def test_nofile_capacity_raises_soft_limit_before_sudo(self) -> None:
        logger = mock.Mock()
        required = cron_runner.REQUIRED_NOFILE_SOFT_LIMIT
        hard = required + 1000
        with mock.patch.object(
            cron_runner.resource,
            "getrlimit",
            side_effect=[(1024, hard), (required, hard)],
        ), mock.patch.object(cron_runner.resource, "setrlimit") as setrlimit:
            self.assertEqual(
                cron_runner._ensure_nofile_capacity(logger),
                (required, hard, True),
            )

        setrlimit.assert_called_once_with(
            resource.RLIMIT_NOFILE,
            (required, hard),
        )
        logger.info.assert_called_once_with(
            "nofile_limit_ready soft=%s hard=%s required=%d raised=%s",
            str(required),
            str(hard),
            required,
            "true",
        )

    def test_nofile_capacity_rejects_low_hard_limit_before_sudo(self) -> None:
        logger = mock.Mock()
        required = cron_runner.REQUIRED_NOFILE_SOFT_LIMIT
        with mock.patch.object(
            cron_runner.resource,
            "getrlimit",
            return_value=(1024, required - 1),
        ), mock.patch.object(cron_runner.resource, "setrlimit") as setrlimit:
            with self.assertRaisesRegex(
                RuntimeError,
                rf"soft=1024 hard={required - 1} required={required}",
            ):
                cron_runner._ensure_nofile_capacity(logger)

        setrlimit.assert_not_called()
        logger.info.assert_not_called()

    def test_permission_preparation_uses_exact_noninteractive_command(self) -> None:
        logger = mock.Mock()
        trade_date = "20260811"
        config = SimpleNamespace(
            level2=SimpleNamespace(root=cron_runner.TRUSTED_LEVEL2_ROOT)
        )
        result_payload = self._permission_result(trade_date)
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(result_payload) + "\n",
        )
        with mock.patch.object(
            cron_runner.subprocess, "run", return_value=completed
        ) as run, mock.patch.object(
            Path,
            "lstat",
            side_effect=AssertionError("unprivileged preflight touched Level 2"),
        ):
            result = cron_runner._prepare_level2_permissions(
                config, trade_date, logger
            )

        self.assertEqual(result, Path("/home/level2_his/20260811"))
        self.assertEqual(
            run.call_args.args[0],
            [
                "/usr/bin/sudo",
                "-n",
                "--",
                str(cron_runner.PRIVILEGED_PERMISSION_HELPER),
                trade_date,
            ],
        )
        self.assertNotIn("shell", run.call_args.kwargs)
        self.assertEqual(run.call_args.kwargs["cwd"], Path("/"))
        self.assertEqual(
            run.call_args.kwargs["env"],
            {
                "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                "LANG": "C",
                "LC_ALL": "C",
            },
        )

    def test_permission_preparation_rejects_helper_nofile_mismatch(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace(
            level2=SimpleNamespace(root=cron_runner.TRUSTED_LEVEL2_ROOT)
        )
        payload = self._permission_result()
        payload["nofile_soft_limit"] = (
            cron_runner.REQUIRED_NOFILE_SOFT_LIMIT - 1
        )
        completed = SimpleNamespace(
            returncode=0,
            stdout=json.dumps(payload),
        )
        with mock.patch.object(
            cron_runner.subprocess,
            "run",
            return_value=completed,
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid nofile soft limit"):
                cron_runner._prepare_level2_permissions(
                    config, "20260811", logger
                )

    def test_permission_preparation_rejects_invalid_helper_result(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace(
            level2=SimpleNamespace(root=cron_runner.TRUSTED_LEVEL2_ROOT)
        )
        payload = {
            "schema_version": 1,
            "trade_date": "20260810",
            "date_root": "/home/level2_his/20260810",
            "mode": "0777",
            "pinned_device": 1,
            "pinned_inode": 2,
            "entries_scanned": 3,
            "entries_changed": 3,
        }
        completed = SimpleNamespace(returncode=0, stdout=json.dumps(payload))
        with mock.patch.object(
            cron_runner.subprocess, "run", return_value=completed
        ):
            with self.assertRaisesRegex(RuntimeError, "invalid result"):
                cron_runner._prepare_level2_permissions(
                    config, "20260811", logger
                )

    def test_permission_preparation_stops_on_sudo_failure(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace(
            level2=SimpleNamespace(root=cron_runner.TRUSTED_LEVEL2_ROOT)
        )
        failed = SimpleNamespace(returncode=1, stdout="sudo denied\n")
        with mock.patch.object(
            cron_runner.subprocess,
            "run",
            return_value=failed,
        ):
            with self.assertRaisesRegex(RuntimeError, "exit code 1"):
                cron_runner._prepare_level2_permissions(
                    config, "20260811", logger
                )

    def test_main_preflights_target_then_permissions_then_level2_and_accounting(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace()
        calls = []
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            cron_runner, "LOG_ROOT", Path(directory)
        ), mock.patch.object(
            cron_runner, "_configure_logging", return_value=logger
        ), mock.patch.object(
            cron_runner, "_validate_runtime_paths", return_value=config
        ), mock.patch.object(
            cron_runner,
            "_trade_context",
            return_value=("20260811", "20260810"),
        ), mock.patch.object(
            cron_runner, "_validate_event_time"
        ), mock.patch.object(
            cron_runner,
            "_validate_target_readiness",
            side_effect=lambda *args: calls.append("target"),
        ), mock.patch.object(
            cron_runner,
            "_prepare_level2_permissions",
            side_effect=lambda *args: calls.append("permissions"),
        ), mock.patch.object(
            cron_runner,
            "_validate_level2_readiness",
            side_effect=lambda *args: calls.append("level2"),
        ), mock.patch.object(
            cron_runner,
            "_run_command",
            side_effect=lambda *args: calls.append("accounting"),
        ), mock.patch.object(
            cron_runner,
            "_validate_outputs",
            side_effect=lambda *args: calls.append("outputs"),
        ):
            self.assertEqual(cron_runner.main(), 0)

        self.assertEqual(
            calls,
            ["target", "permissions", "level2", "accounting", "outputs"],
        )

    def test_main_stops_before_permissions_when_target_preflight_fails(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            cron_runner, "LOG_ROOT", Path(directory)
        ), mock.patch.object(
            cron_runner, "_configure_logging", return_value=logger
        ), mock.patch.object(
            cron_runner, "_validate_runtime_paths", return_value=config
        ), mock.patch.object(
            cron_runner,
            "_trade_context",
            return_value=("20260811", "20260810"),
        ), mock.patch.object(
            cron_runner, "_validate_event_time"
        ), mock.patch.object(
            cron_runner,
            "_validate_target_readiness",
            side_effect=ValueError("target chain incomplete"),
        ), mock.patch.object(
            cron_runner, "_prepare_level2_permissions"
        ) as permissions, mock.patch.object(
            cron_runner, "_run_command"
        ) as accounting:
            self.assertEqual(cron_runner.main(), 1)
        permissions.assert_not_called()
        accounting.assert_not_called()

    def test_main_stops_before_level2_read_when_permission_change_fails(self) -> None:
        logger = mock.Mock()
        config = SimpleNamespace()
        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            cron_runner, "LOG_ROOT", Path(directory)
        ), mock.patch.object(
            cron_runner, "_configure_logging", return_value=logger
        ), mock.patch.object(
            cron_runner, "_validate_runtime_paths", return_value=config
        ), mock.patch.object(
            cron_runner,
            "_trade_context",
            return_value=("20260811", "20260810"),
        ), mock.patch.object(
            cron_runner, "_validate_event_time"
        ), mock.patch.object(
            cron_runner, "_validate_target_readiness"
        ), mock.patch.object(
            cron_runner,
            "_prepare_level2_permissions",
            side_effect=RuntimeError("sudo failed"),
        ), mock.patch.object(
            cron_runner, "_validate_level2_readiness"
        ) as level2, mock.patch.object(
            cron_runner, "_run_command"
        ) as accounting:
            self.assertEqual(cron_runner.main(), 1)
        level2.assert_not_called()
        accounting.assert_not_called()

    def test_output_validation_requires_core_reports_and_logs_summary(self) -> None:
        logger = mock.Mock()
        with tempfile.TemporaryDirectory() as directory:
            data_root = Path(directory)
            day_root = data_root / "20260811"
            day_root.mkdir()
            for filename in cron_runner.REQUIRED_DAY_OUTPUTS:
                path = day_root / filename
                if filename == "daily_summary.json":
                    path.write_text(
                        json.dumps(
                            {
                                "schema_version": 2,
                                "accounting_contract": dict(
                                    cron_runner.accounting_contract()
                                ),
                                "trade_date": "20260811",
                                "mode": "bootstrap",
                                "performance": {
                                    "net_pnl": 1.0,
                                    "daily_return": 0.01,
                                    "position_notional_change": 2.0,
                                    "realized_pnl": 0.4,
                                    "cumulative_realized_pnl": 0.4,
                                    "cumulative_pnl": 1.0,
                                },
                                "trading": {"gross_trade_notional": 3.0},
                                "closing": {"unrealized_pnl": 0.6},
                                "warnings": [],
                            }
                        ),
                        encoding="utf-8",
                    )
                elif filename == "audit.json":
                    path.write_text(
                        json.dumps(
                            {
                                "schema_version": 2,
                                "accounting_contract": dict(
                                    cron_runner.accounting_contract()
                                ),
                                "reconciliation": {
                                    "cost_basis_quantity_equals_holdings": True,
                                    "daily_pnl_equals_realized_plus_unrealized_change": True,
                                    "cumulative_pnl_equals_realized_plus_unrealized": True,
                                    "fully_closed_positions_have_zero_cost_basis": True,
                                },
                            }
                        ),
                        encoding="utf-8",
                    )
                elif filename.endswith(".json"):
                    path.write_text("{}", encoding="utf-8")
                else:
                    path.write_text("header\n", encoding="utf-8")
            (data_root / "daily_account.csv").write_text(
                "trade_date\n20260811\n", encoding="utf-8"
            )
            (data_root / "account_equity_nav.png").write_bytes(b"chart")
            config = SimpleNamespace(data_root=data_root)

            current_cost = SimpleNamespace(states={"000001.SZ": object()})
            with mock.patch.object(
                cron_runner,
                "load_previous_cost_basis",
                return_value=current_cost,
            ) as load_cost, mock.patch.object(
                cron_runner,
                "validate_record_copy",
                return_value=Path("/record/20260811"),
            ) as validate_record:
                cron_runner._validate_outputs(config, "20260811", logger)
            load_cost.assert_called_once_with(data_root, "20260811")
            validate_record.assert_called_once_with(config, "20260811")

            (day_root / "symbol_pnl.csv").unlink()
            with mock.patch.object(
                cron_runner, "load_previous_cost_basis"
            ) as load_cost, mock.patch.object(
                cron_runner, "validate_record_copy"
            ) as validate_record, self.assertRaises(RuntimeError):
                cron_runner._validate_outputs(config, "20260811", logger)
            load_cost.assert_not_called()
            validate_record.assert_not_called()

    def test_crontab_template_runs_at_2030_shanghai_time(self) -> None:
        template = RUNNER_PATH.with_name("fake-portfolio-eod.crontab").read_text(
            encoding="utf-8"
        )
        self.assertIn("CRON_TZ=Asia/Shanghai", template)
        self.assertIn("30 20 * * 1-5", template)
        self.assertEqual(template.count("run_eod_event.py"), 1)


if __name__ == "__main__":
    unittest.main()
