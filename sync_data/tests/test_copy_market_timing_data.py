import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SYNC_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = SYNC_ROOT / "copy_market_timing_data.sh"
CRONTAB = SYNC_ROOT / "copy_train_data.crontab"
INTRADAY_CRONTAB = (
    SYNC_ROOT.parent / "get_position" / "deploy" / "cron" / "intraday-rebalance.crontab"
)


class CopyMarketTimingDataTests(unittest.TestCase):
    def _environment(self, root: Path, source: Path, target: Path) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "TRADING_PIPELINE_TIMING_COPY_SOURCE_DIR": str(source),
                "TRADING_PIPELINE_TIMING_COPY_TARGET_DIR": str(target),
                "TRADING_PIPELINE_TIMING_COPY_PYTHON": str(
                    SYNC_ROOT.parent / ".venv" / "bin" / "python"
                ),
                "TRADING_PIPELINE_TIMING_COPY_LOCK": str(root / "copy.lock"),
                "TRADING_PIPELINE_TIMING_COPY_WAIT_SECONDS": "0",
                "TRADING_PIPELINE_TIMING_COPY_POLL_SECONDS": "1",
            }
        )
        return environment

    def _run(self, environment: dict[str, str]) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), "20260817"],
            check=False,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def test_copies_close_signals_and_refreshes_existing_config(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            close_name = "2026-08-13_signal_close_t5_remove_tui.csv"
            (source / close_name).write_text(
                "symbol,close_price\n000001.SZ,10.0\n", encoding="utf-8"
            )
            (source / "2026-08-10_signal_noon_type0_basic_risk_control.csv").write_text(
                "not consumed by the timing runner\n", encoding="utf-8"
            )
            (source / "ti_cofig").write_text("old thresholds\n", encoding="utf-8")
            environment = self._environment(root, source, target)

            first = self._run(environment)
            self.assertEqual(first.returncode, 0, first.stdout)
            self.assertTrue((target / close_name).is_file())
            self.assertFalse(
                (target / "2026-08-10_signal_noon_type0_basic_risk_control.csv").exists()
            )
            self.assertEqual(
                (target / "ti_cofig").read_text(encoding="utf-8"),
                "old thresholds\n",
            )

            (source / "ti_cofig").write_text("new thresholds\n", encoding="utf-8")
            second = self._run(environment)
            self.assertEqual(second.returncode, 0, second.stdout)
            self.assertEqual(
                (target / "ti_cofig").read_text(encoding="utf-8"),
                "new thresholds\n",
            )

    def test_missing_daily_config_does_not_publish_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            close_name = "2026-08-13_signal_close_t5_remove_tui.csv"
            (source / close_name).write_text("signal\n", encoding="utf-8")

            result = self._run(self._environment(root, source, target))

            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn("ti_cofig", result.stdout)
            self.assertFalse((target / close_name).exists())

    def test_previous_session_close_does_not_satisfy_t_minus_two_requirement(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            previous_close_name = "2026-08-14_signal_close_t5_remove_tui.csv"
            (source / previous_close_name).write_text(
                "previous signal\n", encoding="utf-8"
            )
            (source / "ti_cofig").write_text("thresholds\n", encoding="utf-8")

            result = self._run(self._environment(root, source, target))

            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(
                "2026-08-13_signal_close_t5_remove_tui.csv", result.stdout
            )
            self.assertEqual(list(target.iterdir()), [])

    def test_retries_until_delayed_sources_are_ready(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            target = root / "target"
            source.mkdir()
            target.mkdir()
            environment = self._environment(root, source, target)
            environment["TRADING_PIPELINE_TIMING_COPY_WAIT_SECONDS"] = "3"

            process = subprocess.Popen(
                [str(SCRIPT), "20260817"],
                env=environment,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            assert process.stdout is not None
            first_line = process.stdout.readline()
            self.assertIn("next attempt in 1s", first_line)

            close_name = "2026-08-13_signal_close_t5_remove_tui.csv"
            (source / close_name).write_text("signal\n", encoding="utf-8")
            (source / "ti_cofig").write_text("thresholds\n", encoding="utf-8")
            remainder, _ = process.communicate(timeout=5)

            self.assertEqual(process.returncode, 0, first_line + remainder)
            self.assertTrue((target / close_name).is_file())
            self.assertTrue((target / "ti_cofig").is_file())

    def test_crontab_runs_daily_before_morning_timing(self) -> None:
        template = CRONTAB.read_text(encoding="utf-8")
        self.assertIn("CRON_TZ=Asia/Shanghai", template)
        timing_entries = [
            line
            for line in template.splitlines()
            if "copy_market_timing_data.sh" in line
        ]
        self.assertEqual(len(timing_entries), 1)
        self.assertTrue(timing_entries[0].startswith("0 9 * * * "))

        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn(
            "TRADING_PIPELINE_TIMING_COPY_DEADLINE_TIME:-09:34:00", script
        )
        self.assertIn("TRADING_PIPELINE_TIMING_COPY_POLL_SECONDS:-30", script)
        intraday = INTRADAY_CRONTAB.read_text(encoding="utf-8")
        timing_cron = next(
            line for line in intraday.splitlines() if "--event 0936" in line
        )
        self.assertTrue(timing_cron.startswith("34 9 * * 1-5 "))


if __name__ == "__main__":
    unittest.main()
