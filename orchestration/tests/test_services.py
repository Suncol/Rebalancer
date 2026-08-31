from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestration.calendar import resolve_trade_session
from orchestration.locking import ConcurrentRunError, intraday_date_lock
from orchestration.manual import manual_portfolio_stage_flow
from orchestration.services import (
    BlockedError,
    PipelinePaths,
    portfolio_state,
    require_stage_order,
    run_timing_calculation,
    stage_artifacts,
    timing_commit_status,
)
from orchestration.tasks import portfolio_task, timing_task


class CalendarTests(unittest.TestCase):
    def test_previous_date_uses_xshg_calendar(self) -> None:
        session = resolve_trade_session("20260810", require_session=True)
        self.assertIsNotNone(session)
        assert session is not None
        self.assertEqual(session.trade_date, "20260810")
        self.assertEqual(session.previous_session, "20260807")

    def test_non_session_can_skip_or_fail_explicitly(self) -> None:
        self.assertIsNone(resolve_trade_session("20260809"))
        with self.assertRaisesRegex(ValueError, "not an XSHG session"):
            resolve_trade_session("20260809", require_session=True)


class StateContractTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.paths = PipelinePaths.from_root(self.root)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _state(self, completed: list[str]) -> None:
        path = self.paths.portfolio_state_root / "20260810" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        rounds = {}
        if "0936" in completed:
            rounds["morning"] = {
                "planning_stage": "0936",
                "release_stage": "1035",
            }
        if "1310" in completed:
            rounds["afternoon"] = {
                "planning_stage": "1310",
                "release_stage": "1405",
            }
        path.write_text(
            json.dumps(
                {
                    "trade_date": "20260810",
                    "completed_stages": completed,
                    "rounds": rounds,
                }
            ),
            encoding="utf-8",
        )

    def test_exact_prefix_controls_next_stage(self) -> None:
        self._state(["0930", "0936"])
        self.assertFalse(require_stage_order(self.paths, "20260810", "1035"))
        with self.assertRaisesRegex(BlockedError, "requires completed_stages"):
            require_stage_order(self.paths, "20260810", "1310")

    def test_invalid_prefix_is_rejected(self) -> None:
        self._state(["0930", "1035"])
        with self.assertRaisesRegex(ValueError, "not a valid prefix"):
            portfolio_state(self.paths, "20260810")

    def test_partial_public_artifact_blocks_rerun(self) -> None:
        self._state(["0930"])
        target = stage_artifacts(self.paths, "20260810", "0936")[0]
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("partial", encoding="utf-8")
        with self.assertRaisesRegex(BlockedError, "manual inspection"):
            require_stage_order(self.paths, "20260810", "0936")

    def test_timing_requires_csv_state_and_audit_triplet(self) -> None:
        date = "20260810"
        state = self.paths.timing_state_root / (date + ".json")
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(
            json.dumps({"trade_date": date, "morning": {"decision": {}}}),
            encoding="utf-8",
        )
        self.assertEqual(timing_commit_status(self.paths, date, "0936"), "partial")
        audit = self.paths.timing_audit_root / (date + "_0936_timing.json")
        signal = self.paths.timing_signal_root / (date + "_0936_timing.csv")
        audit.parent.mkdir(parents=True, exist_ok=True)
        signal.parent.mkdir(parents=True, exist_ok=True)
        audit.write_text("{}", encoding="utf-8")
        signal.write_text("date,stage\n", encoding="utf-8")
        self.assertEqual(
            timing_commit_status(self.paths, date, "0936"), "committed"
        )


class LockAndTaskSafetyTests(unittest.TestCase):
    def test_manual_and_automatic_share_a_nonblocking_date_lock(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with intraday_date_lock(root, "20260810"):
                with self.assertRaises(ConcurrentRunError):
                    with intraday_date_lock(root, "20260810"):
                        self.fail("second lock should not be acquired")

    def test_mutating_prefect_tasks_never_retry(self) -> None:
        self.assertEqual(timing_task.retries, 0)
        self.assertEqual(portfolio_task.retries, 0)
        self.assertFalse(timing_task.persist_result)
        self.assertFalse(portfolio_task.persist_result)

    def test_manual_bootstrap_arguments_are_stage_scoped(self) -> None:
        with self.assertRaisesRegex(ValueError, "only for stage 0930"):
            manual_portfolio_stage_flow.fn(
                "20260810", "1035", previous_position="position.csv"
            )
        with self.assertRaisesRegex(ValueError, "only for stage 0936"):
            manual_portfolio_stage_flow.fn(
                "20260810", "1310", previous_afternoon_code="10"
            )
        with self.assertRaisesRegex(ValueError, "0936 or 1310"):
            manual_portfolio_stage_flow.fn(
                "20260810", "1405", run_timing_if_missing=True
            )

    def test_timing_service_forwards_verified_bootstrap_without_guessing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths = PipelinePaths.from_root(directory)
            parser = mock.Mock()
            parsed = object()
            parser.parse_args.return_value = parsed
            with (
                mock.patch(
                    "orchestration.services.timing_commit_status",
                    side_effect=["missing", "committed"],
                ),
                mock.patch(
                    "market_timing.run_timing_position._parser",
                    return_value=parser,
                ),
                mock.patch(
                    "market_timing.run_timing_position.run",
                    return_value={"status": "ok"},
                ) as runner,
            ):
                result = run_timing_calculation(
                    paths,
                    "20260810",
                    "0936",
                    wait_for_window=False,
                    previous_afternoon_code="10",
                )
        argv = parser.parse_args.call_args.args[0]
        self.assertIn("--previous-afternoon-code", argv)
        self.assertEqual(argv[argv.index("--previous-afternoon-code") + 1], "10")
        runner.assert_called_once_with(parsed)
        self.assertEqual(result, {"status": "ok"})


class ProtectedLogicTests(unittest.TestCase):
    def test_imported_business_logic_matches_reviewed_hash_manifest(self) -> None:
        repo = Path(__file__).resolve().parents[2]
        manifest = repo / "contracts" / "protected_logic.sha256"
        for raw_line in manifest.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            expected, relative = line.split(None, 1)
            path = repo / relative.strip()
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertEqual(actual, expected, str(path))


if __name__ == "__main__":
    unittest.main()
