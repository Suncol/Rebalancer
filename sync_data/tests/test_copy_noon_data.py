import os
import subprocess
import tempfile
import unittest
from pathlib import Path


SYNC_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = SYNC_ROOT.parent
SCRIPT = SYNC_ROOT / "copy_noon_data.sh"
CRONTAB = SYNC_ROOT / "copy_train_data.crontab"
INTRADAY_CRONTAB = (
    REPO_ROOT / "get_position" / "deploy" / "cron" / "intraday-rebalance.crontab"
)


class CopyNoonDataTests(unittest.TestCase):
    def _environment(
        self, root: Path, source: Path, factor_target: Path, signal_target: Path
    ) -> dict[str, str]:
        environment = os.environ.copy()
        environment.update(
            {
                "TRADING_PIPELINE_NOON_COPY_SOURCE_DIR": str(source),
                "TRADING_PIPELINE_NOON_COPY_FACTOR_TARGET_DIR": str(factor_target),
                "TRADING_PIPELINE_NOON_COPY_SIGNAL_TARGET_DIR": str(signal_target),
                "TRADING_PIPELINE_NOON_COPY_PYTHON": str(
                    REPO_ROOT / ".venv" / "bin" / "python"
                ),
                "TRADING_PIPELINE_NOON_COPY_LOCK": str(root / "copy.lock"),
                "TRADING_PIPELINE_NOON_COPY_WAIT_SECONDS": "0",
                "TRADING_PIPELINE_NOON_COPY_POLL_SECONDS": "1",
            }
        )
        return environment

    def _run(
        self, environment: dict[str, str], copy_date: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), copy_date],
            check=False,
            env=environment,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )

    def test_copies_factors_and_signal_to_their_own_directories(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            factor_target = root / "market_timing"
            signal_target = root / "signals"
            source.mkdir()
            factor_target.mkdir()
            signal_target.mkdir()

            config_name = "ti_cofig"
            previous_name = (
                "2026-08-07_signal_noon_type0_basic_risk_control.csv"
            )
            current_name = (
                "2026-08-10_signal_noon_type0_basic_risk_control.csv"
            )
            (source / config_name).write_text("thresholds\n", encoding="utf-8")
            (source / previous_name).write_text("previous factor\n", encoding="utf-8")
            (source / current_name).write_text("current signal\n", encoding="utf-8")

            result = self._run(
                self._environment(root, source, factor_target, signal_target),
                "20260810",
            )

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(
                (factor_target / config_name).read_bytes(),
                (source / config_name).read_bytes(),
            )
            self.assertEqual(
                (factor_target / previous_name).read_bytes(),
                (source / previous_name).read_bytes(),
            )
            self.assertFalse((factor_target / current_name).exists())
            self.assertEqual(
                (signal_target / current_name).read_bytes(),
                (source / current_name).read_bytes(),
            )
            self.assertFalse((signal_target / previous_name).exists())
            self.assertFalse((signal_target / config_name).exists())
            self.assertIn("previous XSHG session: 2026-08-07", result.stdout)

    def test_missing_source_does_not_publish_any_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            factor_target = root / "market_timing"
            signal_target = root / "signals"
            source.mkdir()
            factor_target.mkdir()
            signal_target.mkdir()
            (source / "ti_cofig").write_text("thresholds\n", encoding="utf-8")
            (source / "2026-08-10_signal_noon_type0_basic_risk_control.csv").write_text(
                "previous factor\n", encoding="utf-8"
            )

            result = self._run(
                self._environment(root, source, factor_target, signal_target),
                "20260811",
            )

            self.assertNotEqual(result.returncode, 0, result.stdout)
            self.assertIn(
                "2026-08-11_signal_noon_type0_basic_risk_control.csv",
                result.stdout,
            )
            self.assertEqual(list(factor_target.iterdir()), [])
            self.assertEqual(list(signal_target.iterdir()), [])

    def test_retries_after_transient_staging_mismatch(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            factor_target = root / "market_timing"
            signal_target = root / "signals"
            fake_bin = root / "bin"
            source.mkdir()
            factor_target.mkdir()
            signal_target.mkdir()
            fake_bin.mkdir()

            (source / "ti_cofig").write_text("thresholds\n", encoding="utf-8")
            previous_name = (
                "2026-08-10_signal_noon_type0_basic_risk_control.csv"
            )
            current_name = (
                "2026-08-11_signal_noon_type0_basic_risk_control.csv"
            )
            (source / previous_name).write_text("previous factor\n", encoding="utf-8")
            (source / current_name).write_text("current signal\n", encoding="utf-8")

            marker = root / "cmp.failed"
            fake_cmp = fake_bin / "cmp"
            fake_cmp.write_text(
                "#!/usr/bin/env bash\n"
                f"if [[ ! -e {marker!s} ]]; then\n"
                f"    touch {marker!s}\n"
                "    exit 1\n"
                "fi\n"
                "exec /usr/bin/cmp \"$@\"\n",
                encoding="utf-8",
            )
            fake_cmp.chmod(0o755)

            environment = self._environment(
                root, source, factor_target, signal_target
            )
            environment["TRADING_PIPELINE_NOON_COPY_WAIT_SECONDS"] = "3"
            environment["PATH"] = f"{fake_bin}:{environment['PATH']}"
            result = self._run(environment, "20260811")

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("Attempt failed: staged copy differs from source", result.stdout)
            self.assertIn("next attempt in 1s", result.stdout)
            self.assertEqual(
                (factor_target / previous_name).read_text(encoding="utf-8"),
                "previous factor\n",
            )
            self.assertEqual(
                (signal_target / current_name).read_text(encoding="utf-8"),
                "current signal\n",
            )

    def test_non_session_is_a_successful_no_op(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source"
            factor_target = root / "market_timing"
            signal_target = root / "signals"
            source.mkdir()
            factor_target.mkdir()
            signal_target.mkdir()

            result = self._run(
                self._environment(root, source, factor_target, signal_target),
                "20260809",
            )

            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertIn("not an XSHG session", result.stdout)
            self.assertEqual(list(factor_target.iterdir()), [])
            self.assertEqual(list(signal_target.iterdir()), [])

    def test_crontab_runs_noon_copy_at_1300_shanghai_time(self) -> None:
        template = CRONTAB.read_text(encoding="utf-8")
        self.assertIn("CRON_TZ=Asia/Shanghai", template)
        entries = [
            line for line in template.splitlines() if "copy_noon_data.sh" in line
        ]
        self.assertEqual(len(entries), 1)
        self.assertTrue(entries[0].startswith("0 13 * * * "))

        script = SCRIPT.read_text(encoding="utf-8")
        self.assertIn("TRADING_PIPELINE_NOON_COPY_DEADLINE_TIME:-13:08:00", script)
        self.assertIn("TRADING_PIPELINE_NOON_COPY_POLL_SECONDS:-30", script)
        intraday = INTRADAY_CRONTAB.read_text(encoding="utf-8")
        timing_cron = next(
            line for line in intraday.splitlines() if "--event 1310" in line
        )
        self.assertTrue(timing_cron.startswith("8 13 * * 1-5 "))


if __name__ == "__main__":
    unittest.main()
