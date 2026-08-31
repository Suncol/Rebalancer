import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from get_position.run_intraday_rebalance import STAGE_EXECUTION_WINDOWS
from market_timing.run_timing_position import STAGE_WINDOWS


REPO_ROOT = Path(__file__).resolve().parents[2]
RUNNER_PATH = REPO_ROOT / "get_position" / "deploy" / "cron" / "run_intraday_event.py"
SPEC = importlib.util.spec_from_file_location("run_intraday_event", RUNNER_PATH)
assert SPEC is not None and SPEC.loader is not None
cron_runner = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = cron_runner
SPEC.loader.exec_module(cron_runner)


class IntradayCronTests(unittest.TestCase):
    def test_command_routes_match_live_contract(self):
        morning = cron_runner._portfolio_command("20260811", "0930")
        self.assertEqual(morning[-2:], ["--price-mode", "reference_close"])
        planning = cron_runner._portfolio_command("20260811", "0936")
        self.assertEqual(planning[-2:], ["--price-mode", "current"])
        release = cron_runner._portfolio_command("20260811", "1035")
        self.assertNotIn("--price-mode", release)
        afternoon_release = cron_runner._portfolio_command("20260811", "1405")
        self.assertNotIn("--price-mode", afternoon_release)
        timing = cron_runner._timing_command("20260811", "1310")
        self.assertIn("market_timing.run_timing_position", timing)
        self.assertEqual(timing[timing.index("--stage") + 1], "1310")
        self.assertIn("--wait-for-window", timing)
        self.assertEqual(
            timing[timing.index("--window-flush-delay-seconds") + 1], "6"
        )
        self.assertEqual(
            timing[timing.index("--min-valid-symbol-ratio") + 1], "0.8"
        )

    def test_scheduled_event_launch_times(self):
        self.assertEqual(
            cron_runner.EVENTS["0930_sync"].launch_at.strftime("%H:%M:%S"),
            "09:29:00",
        )
        self.assertEqual(
            cron_runner.EVENTS["0936"].launch_at.strftime("%H:%M:%S"),
            "09:34:30",
        )
        self.assertEqual(
            cron_runner.EVENTS["1035"].launch_at.strftime("%H:%M:%S"),
            "10:35:00",
        )
        self.assertEqual(
            cron_runner.EVENTS["1310"].launch_at.strftime("%H:%M:%S"),
            "13:08:13",
        )
        self.assertEqual(
            cron_runner.EVENTS["1405"].launch_at.strftime("%H:%M:%S"),
            "14:04:00",
        )

    def test_1405_is_published_early_without_changing_its_execution_window(self):
        crontab_path = (
            REPO_ROOT
            / "get_position"
            / "deploy"
            / "cron"
            / "intraday-rebalance.crontab"
        )
        matching_lines = [
            line
            for line in crontab_path.read_text(encoding="utf-8").splitlines()
            if "--event 1405" in line
        ]

        self.assertEqual(len(matching_lines), 1)
        self.assertTrue(matching_lines[0].startswith("4 14 * * 1-5 "))
        self.assertEqual(cron_runner.WINDOWS["1405"], "1405_1455")
        self.assertEqual(STAGE_EXECUTION_WINDOWS["1405"], ("1405", "1455"))

    def test_timing_probes_leave_expected_buffer_before_trading_stages(self):
        expected_buffers = {"0936": 30.0, "1310": 47.0}
        for stage, expected_seconds in expected_buffers.items():
            probe_end = datetime.strptime(
                STAGE_WINDOWS[stage].end, "%H:%M:%S.%f"
            )
            stage_start = datetime.strptime(
                STAGE_EXECUTION_WINDOWS[stage][0], "%H%M"
            )
            self.assertEqual(
                (stage_start - probe_end).total_seconds(), expected_seconds
            )

    def test_event_time_gates_prevent_early_and_late_execution(self):
        zone = ZoneInfo("Asia/Shanghai")
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["0936"], datetime(2026, 8, 11, 9, 33, tzinfo=zone)
            )
        self.assertEqual(
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["0936"],
                datetime(2026, 8, 11, 9, 34, tzinfo=zone),
            ),
            30.0,
        )
        self.assertEqual(
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["0936"],
                datetime(2026, 8, 11, 9, 34, 30, tzinfo=zone),
            ),
            0.0,
        )
        self.assertEqual(
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["1310"],
                datetime(2026, 8, 11, 13, 8, tzinfo=zone),
            ),
            13.0,
        )
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["1405"],
                datetime(2026, 8, 11, 14, 2, 59, tzinfo=zone),
            )
        self.assertEqual(
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["1405"],
                datetime(2026, 8, 11, 14, 3, tzinfo=zone),
            ),
            60.0,
        )
        self.assertEqual(
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["1405"],
                datetime(2026, 8, 11, 14, 4, tzinfo=zone),
            ),
            0.0,
        )
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["0930"], datetime(2026, 8, 11, 9, 30, tzinfo=zone)
            )
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._seconds_until_launch(
                cron_runner.EVENTS["0930_sync"],
                datetime(2026, 8, 11, 9, 30, tzinfo=zone),
            )

    def test_0930_plans_without_syncing_until_the_sync_event(self):
        logger = mock.Mock()
        with (
            mock.patch.object(cron_runner, "_portfolio_state", return_value=(False, ())),
            mock.patch.object(cron_runner, "_run_command") as run_command,
            mock.patch.object(cron_runner, "_validate_stage_commit") as validate,
        ):
            cron_runner._run_event(cron_runner.EVENTS["0930"], "20260811", logger)

        run_command.assert_called_once_with(
            cron_runner._portfolio_command("20260811", "0930"), logger
        )
        validate.assert_called_once_with("20260811", "0930", logger)

    def test_0930_sync_validates_and_copies_without_replanning(self):
        logger = mock.Mock()
        with (
            mock.patch.object(cron_runner, "_run_command") as run_command,
            mock.patch.object(cron_runner, "_validate_stage_commit") as validate,
        ):
            cron_runner._run_event(
                cron_runner.EVENTS["0930_sync"], "20260811", logger
            )

        validate.assert_called_once_with("20260811", "0930", logger)
        run_command.assert_called_once_with(
            cron_runner._sync_command("20260811", "0930"), logger
        )

    def test_other_portfolio_events_still_run_and_sync_together(self):
        logger = mock.Mock()
        with (
            mock.patch.object(
                cron_runner,
                "_portfolio_state",
                return_value=(True, ("0930", "0936")),
            ),
            mock.patch.object(cron_runner, "_run_command") as run_command,
            mock.patch.object(cron_runner, "_validate_stage_commit") as validate,
        ):
            cron_runner._run_event(cron_runner.EVENTS["1035"], "20260811", logger)

        self.assertEqual(
            run_command.call_args_list,
            [
                mock.call(cron_runner._portfolio_command("20260811", "1035"), logger),
                mock.call(cron_runner._sync_command("20260811", "1035"), logger),
            ],
        )
        validate.assert_called_once_with("20260811", "1035", logger)

    def test_crontab_separates_0930_planning_and_sync(self):
        crontab = (
            REPO_ROOT
            / "get_position"
            / "deploy"
            / "cron"
            / "intraday-rebalance.crontab"
        ).read_text(encoding="utf-8").splitlines()
        planning = [line for line in crontab if line.endswith("--event 0930")]
        syncing = [line for line in crontab if line.endswith("--event 0930_sync")]

        self.assertEqual(len(planning), 1)
        self.assertTrue(planning[0].startswith("25 9 * * 1-5 "))
        self.assertEqual(len(syncing), 1)
        self.assertTrue(syncing[0].startswith("29 9 * * 1-5 "))

    def test_portfolio_prerequisites_require_exact_prefix(self):
        spec = cron_runner.EVENTS["1035"]
        self.assertFalse(
            cron_runner._require_portfolio_prerequisites(
                spec, True, ("0930", "0936")
            )
        )
        with self.assertRaises(cron_runner.BlockedError):
            cron_runner._require_portfolio_prerequisites(spec, True, ("0930",))
        self.assertTrue(
            cron_runner._require_portfolio_prerequisites(
                spec, True, ("0930", "0936", "1035")
            )
        )

    def test_portfolio_state_rejects_non_prefix_stages(self):
        with tempfile.TemporaryDirectory() as directory:
            state_root = Path(directory)
            day_root = state_root / "20260811"
            day_root.mkdir()
            (day_root / "state.json").write_text(
                json.dumps(
                    {
                        "trade_date": "20260811",
                        "completed_stages": ["0930", "1035"],
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(cron_runner, "PORTFOLIO_STATE_ROOT", state_root):
                with self.assertRaises(ValueError):
                    cron_runner._portfolio_state("20260811")

    def test_portfolio_state_rejects_a_locked_plan_from_the_old_schedule(self):
        with tempfile.TemporaryDirectory() as directory:
            state_root = Path(directory)
            day_root = state_root / "20260811"
            day_root.mkdir()
            (day_root / "state.json").write_text(
                json.dumps(
                    {
                        "trade_date": "20260811",
                        "completed_stages": ["0930", "0936"],
                        "rounds": {
                            "morning": {
                                "planning_stage": "0936",
                                "release_stage": "1036",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(cron_runner, "PORTFOLIO_STATE_ROOT", state_root):
                with self.assertRaisesRegex(ValueError, "incompatible morning schedule"):
                    cron_runner._portfolio_state("20260811")

    def test_sync_script_copies_signal_and_each_stage_target_but_not_timing(self):
        script = REPO_ROOT / "sync_data" / "copy_daily_outputs.sh"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source_root = root / "source"
            signal_target = root / "signal-target"
            position_target = root / "position-target"
            (source_root / "signals").mkdir(parents=True)
            (source_root / "target_position").mkdir()
            (source_root / "timing_signals").mkdir()
            signal_target.mkdir()
            position_target.mkdir()
            (source_root / "signals" / "20260811_signal.csv").write_text(
                "symbol,signal\n000001.SZ,1\n", encoding="utf-8"
            )
            environment = os.environ.copy()
            environment.update(
                {
                    "TRADING_PIPELINE_DAILY_COPY_SOURCE_ROOT": str(source_root),
                    "TRADING_PIPELINE_FACTOR_COPY_DIR": str(signal_target),
                    "TRADING_PIPELINE_POSITION_COPY_DIR": str(position_target),
                    "TRADING_PIPELINE_DAILY_COPY_LOCK": str(root / "copy.lock"),
                }
            )
            subprocess.run(
                [str(script), "signal", "20260811"],
                check=True,
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            self.assertTrue((signal_target / "20260811_signal.csv").is_file())

            for timing_stage in ("0936", "1310"):
                timing_filename = f"20260811_{timing_stage}_timing.csv"
                (source_root / "timing_signals" / timing_filename).write_text(
                    f"date,stage,target_exposure\n20260811,{timing_stage},1\n",
                    encoding="utf-8",
                )
                subprocess.run(
                    [str(script), "timing-stage", timing_stage, "20260811"],
                    check=True,
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                self.assertFalse((position_target / timing_filename).exists())

            for stage, window in cron_runner.WINDOWS.items():
                filename = f"zzq_portfolio_20260811_{window}.csv"
                (source_root / "target_position" / filename).write_text(
                    "symbol,weight\n000001.SZ,0.01\n", encoding="utf-8"
                )
                subprocess.run(
                    [str(script), "position-stage", stage, "20260811"],
                    check=True,
                    env=environment,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                self.assertEqual(
                    (position_target / filename).read_text(encoding="utf-8"),
                    "symbol,weight\n000001.SZ,0.01\n",
                )


if __name__ == "__main__":
    unittest.main()
