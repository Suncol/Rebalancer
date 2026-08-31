from __future__ import annotations

import unittest
from datetime import datetime, time as wall_time, timezone
from unittest import mock
from zoneinfo import ZoneInfo

from prefect.runtime import flow_run

from orchestration.automatic import (
    _enforce_automatic_deadline,
    _scheduled_trade_date,
)
from orchestration.contracts import (
    AUTOMATIC_INTRADAY_EVENTS,
    PORTFOLIO_STAGES,
    SCHEDULED_DEPLOYMENTS,
    STAGE_CONTRACTS,
)
from orchestration.serve import TIMEZONE, build_deployments
from orchestration.services import BlockedError


class SchedulingContractTests(unittest.TestCase):
    def test_five_stage_prefix_and_windows_are_unchanged(self) -> None:
        self.assertEqual(
            PORTFOLIO_STAGES, ("0930", "0936", "1035", "1310", "1405")
        )
        self.assertEqual(
            [STAGE_CONTRACTS[stage].required_completed for stage in PORTFOLIO_STAGES],
            [
                (),
                ("0930",),
                ("0930", "0936"),
                ("0930", "0936", "1035"),
                ("0930", "0936", "1035", "1310"),
            ],
        )
        self.assertEqual(
            [STAGE_CONTRACTS[stage].execution_window for stage in PORTFOLIO_STAGES],
            [
                "0930_0936",
                "0936_1035",
                "1035_1130",
                "1310_1405",
                "1405_1455",
            ],
        )

    def test_prefect_registry_replaces_every_tracked_cron_schedule(self) -> None:
        by_name = {item.name: item for item in SCHEDULED_DEPLOYMENTS}
        self.assertEqual(len(by_name), 14)
        self.assertEqual(by_name["data-training-0350"].cron, "50 3 * * *")
        self.assertEqual(by_name["feature-signal-0400"].cron, "0 4 * * *")
        self.assertEqual(by_name["data-noon-1300"].cron, "0 13 * * *")
        self.assertEqual(
            by_name["fake-portfolio-eod-2030"].cron, "30 20 * * 1-5"
        )
        for event, contract in AUTOMATIC_INTRADAY_EVENTS.items():
            self.assertEqual(by_name["intraday-" + event].cron, contract.cron)

    def test_automatic_catch_up_deadlines_end_at_execution_boundaries(self) -> None:
        expected = {
            "signal": wall_time(9, 30),
            "0930": wall_time(9, 30),
            "0930_sync": wall_time(9, 30),
            "0936": wall_time(10, 35),
            "1035": wall_time(11, 30),
            "1310": wall_time(14, 5),
            "1405": wall_time(14, 55),
        }
        self.assertEqual(
            {
                event: contract.latest_automatic_start
                for event, contract in AUTOMATIC_INTRADAY_EVENTS.items()
            },
            expected,
        )

    def test_deployments_have_shanghai_timezone_and_single_run_limit(self) -> None:
        deployments = build_deployments()
        self.assertEqual(len(deployments), len(SCHEDULED_DEPLOYMENTS))
        self.assertTrue(all("manual" not in item.name for item in deployments))
        for deployment in deployments:
            self.assertEqual(deployment.concurrency_limit, 1)
            self.assertEqual(len(deployment.schedules), 1)
            schedule = deployment.schedules[0].schedule
            self.assertEqual(schedule.timezone, TIMEZONE)

    def test_queued_deployment_uses_original_scheduled_shanghai_date(self) -> None:
        scheduled = datetime(2026, 8, 27, 16, 30, tzinfo=timezone.utc)
        with mock.patch.object(flow_run, "scheduled_start_time", scheduled):
            self.assertEqual(_scheduled_trade_date(), "20260828")

    def test_automatic_timing_can_be_late_but_not_past_execution_window(self) -> None:
        zone = ZoneInfo("Asia/Shanghai")
        with mock.patch("orchestration.automatic.datetime") as clock:
            clock.now.return_value = datetime(2026, 8, 28, 10, 34, tzinfo=zone)
            _enforce_automatic_deadline("0936", "20260828")
            clock.now.return_value = datetime(2026, 8, 28, 10, 35, tzinfo=zone)
            with self.assertRaisesRegex(BlockedError, "must start before"):
                _enforce_automatic_deadline("0936", "20260828")

    def test_queued_intraday_event_cannot_cross_trade_dates(self) -> None:
        zone = ZoneInfo("Asia/Shanghai")
        with mock.patch("orchestration.automatic.datetime") as clock:
            clock.now.return_value = datetime(2026, 8, 28, 9, 20, tzinfo=zone)
            with self.assertRaisesRegex(BlockedError, "stale"):
                _enforce_automatic_deadline("signal", "20260827")


if __name__ == "__main__":
    unittest.main()
