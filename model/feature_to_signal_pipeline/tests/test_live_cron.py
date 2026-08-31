from __future__ import annotations

import subprocess
import unittest
from pathlib import Path


PIPELINE_ROOT = Path(__file__).resolve().parents[1]
CRON_ROOT = PIPELINE_ROOT / "deploy" / "cron"
CRONTAB = CRON_ROOT / "feature-to-signal.crontab"
RUNNER = CRON_ROOT / "run_live_signal_slot.sh"
INSTALLER = CRON_ROOT / "install.sh"
SYSTEMD_TIMER = (
    PIPELINE_ROOT / "deploy" / "systemd" / "feature-to-signal-0910.timer"
)


class LiveCronDeploymentTests(unittest.TestCase):
    def test_crontab_uses_configured_wall_times(self) -> None:
        lines = [
            line
            for line in CRONTAB.read_text(encoding="utf-8").splitlines()
            if line and line[0].isdigit()
        ]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].split()[:5], ["0", "4", "*", "*", "*"])
        self.assertEqual(lines[1].split()[:5], ["5", "9", "*", "*", "*"])
        self.assertTrue(lines[0].endswith("run_live_signal_slot.sh 0400"))
        self.assertTrue(lines[1].endswith("run_live_signal_slot.sh 0910"))

    def test_crontab_uses_shanghai_timezone_and_managed_markers(self) -> None:
        text = CRONTAB.read_text(encoding="utf-8")
        self.assertIn("CRON_TZ=Asia/Shanghai", text)
        self.assertEqual(
            text.count("# BEGIN trading_pipeline feature-to-signal"), 1
        )
        self.assertEqual(text.count("# END trading_pipeline feature-to-signal"), 1)

    def test_systemd_rollback_timer_matches_final_wall_time(self) -> None:
        text = SYSTEMD_TIMER.read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 09:05:00 Asia/Shanghai", text)
        self.assertIn("Unit=feature-to-signal@0910.service", text)

    def test_runner_preserves_service_runtime_contract(self) -> None:
        text = RUNNER.read_text(encoding="utf-8")
        self.assertIn("export PYTHONUNBUFFERED=1", text)
        self.assertIn("export TZ=Asia/Shanghai", text)
        self.assertIn('readonly timeout_duration="6h"', text)
        self.assertIn("--signal=TERM --kill-after=60s", text)
        self.assertIn('cd -- "$pipeline_root"', text)
        self.assertIn('--config "$config"', text)
        self.assertIn('--slot "$slot"', text)
        self.assertIn('logs/cron', text)

    def test_shell_deployment_files_parse(self) -> None:
        for path in (RUNNER, INSTALLER):
            completed = subprocess.run(
                ["bash", "-n", str(path)],
                check=False,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            self.assertEqual(completed.returncode, 0, completed.stdout)


if __name__ == "__main__":
    unittest.main()
