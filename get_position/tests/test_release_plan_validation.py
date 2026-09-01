from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from get_position.intraday_rebalance import (
    IntradayRules,
    ORDER_COLUMNS,
    build_intraday_rules,
)
from get_position.run_intraday_rebalance import (
    AFTERNOON_ROUND,
    MORNING_ROUND,
    RebalanceRound,
    _run_release_stage,
    _stage_paths,
)
from get_position.trading_units import TradingUnitPolicy


class LockedReleasePlanValidationTest(unittest.TestCase):
    trade_date = pd.Timestamp("2026-08-11")

    @staticmethod
    def _rules() -> IntradayRules:
        policy = TradingUnitPolicy()
        return build_intraday_rules(
            capital=100000,
            max_security_weight=1,
            max_industry_weight=1,
            lot_size=policy.quantity_step_shares,
            max_stage_turnover_rate=0.02,
            target_value_tolerance_peak_rate=0.001,
            excluded_bottom_count=1,
            trading_units=policy,
        )

    def _write_csv(self, path: Path, frame: pd.DataFrame) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        frame.to_csv(path, index=False)

    def _build_fixture(
        self, root: Path, round_spec: RebalanceRound
    ) -> tuple[dict[str, Path], IntradayRules]:
        paths = _stage_paths(
            trade_date=self.trade_date,
            output_root=root / "target_position",
            state_root=root / "state",
            order_root=root / "orders",
            stage_template="zzq_portfolio_{trade_date}_{window}.csv",
        )
        rules = self._rules()
        planning_stage = round_spec.planning_stage
        release_stage = round_spec.release_stage

        before_target = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "688001.SH"],
                "weight": [0.005, 0.004],
                "holding_number": [500, 400],
                "date": ["20260811", "20260811"],
            }
        )
        before_sellable = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "688001.SH"],
                "holding_number": [500, 400],
                "sellable_number": [200, 200],
                "locked_number": [300, 200],
                "date": ["20260811", "20260811"],
                "stage": [planning_stage, planning_stage],
            }
        )
        locked_target = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "688001.SH"],
                "weight": [0.004, 0.006],
                "holding_number": [400, 600],
                "date": ["20260811", "20260811"],
            }
        )
        locked_sellable = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "688001.SH"],
                "holding_number": [400, 600],
                "sellable_number": [100, 200],
                "locked_number": [300, 400],
                "date": ["20260811", "20260811"],
                "stage": [release_stage, release_stage],
            }
        )
        locked_orders = pd.DataFrame(
            [
                {
                    "symbol": "000001.SZ",
                    "side": "SELL",
                    "order_number": 100,
                    "reference_price": 1.0,
                    "notional": 100.0,
                    "rank": 2,
                    "industry": "Banks",
                    "reason": "planned_rebalance",
                    "date": "20260811",
                    "stage": release_stage,
                },
                {
                    "symbol": "688001.SH",
                    "side": "BUY",
                    "order_number": 200,
                    "reference_price": 1.0,
                    "notional": 200.0,
                    "rank": 1,
                    "industry": "Technology",
                    "reason": "planned_rebalance",
                    "date": "20260811",
                    "stage": release_stage,
                },
            ],
            columns=ORDER_COLUMNS,
        )

        self._write_csv(paths[f"target_{planning_stage}"], before_target)
        self._write_csv(paths[f"sellable_{planning_stage}"], before_sellable)
        self._write_csv(paths[f"planned_target_{release_stage}"], locked_target)
        self._write_csv(
            paths[f"planned_sellable_{release_stage}"], locked_sellable
        )
        self._write_csv(paths[f"planned_orders_{release_stage}"], locked_orders)

        planning_audit = {
            "trade_date": "20260811",
            "stage": planning_stage,
            "run_status": "ok",
            "warnings": [],
        }
        paths[f"audit_{planning_stage}"].parent.mkdir(
            parents=True, exist_ok=True
        )
        paths[f"audit_{planning_stage}"].write_text(
            json.dumps(planning_audit), encoding="utf-8"
        )
        state = {
            "version": 3,
            "trade_date": "20260811",
            "completed_stages": (
                ["0930", "0936"]
                if round_spec == MORNING_ROUND
                else ["0930", "0936", "1035", "1310"]
            ),
            "latest_stage": planning_stage,
            "rounds": {
                round_spec.name: {
                    "planning_stage": planning_stage,
                    "release_stage": release_stage,
                }
            },
        }
        paths["state"].parent.mkdir(parents=True, exist_ok=True)
        paths["state"].write_text(json.dumps(state), encoding="utf-8")
        return paths, rules

    def _assert_release_failed_closed(
        self, paths: dict[str, Path], release_stage: str, state_before: str
    ) -> None:
        for artifact in ("target", "sellable", "orders", "audit"):
            self.assertFalse(paths[f"{artifact}_{release_stage}"].exists())
        self.assertEqual(paths["state"].read_text(encoding="utf-8"), state_before)

    def test_both_release_stages_reject_an_invalid_star_market_order_unit(
        self,
    ) -> None:
        for round_spec in (MORNING_ROUND, AFTERNOON_ROUND):
            with self.subTest(stage=round_spec.release_stage):
                with tempfile.TemporaryDirectory() as directory:
                    paths, rules = self._build_fixture(
                        Path(directory), round_spec
                    )
                    order_path = paths[
                        f"planned_orders_{round_spec.release_stage}"
                    ]
                    orders = pd.read_csv(order_path)
                    orders.loc[
                        orders["symbol"].eq("688001.SH"), "order_number"
                    ] = 100
                    self._write_csv(order_path, orders)
                    state_before = paths["state"].read_text(encoding="utf-8")

                    with self.assertRaisesRegex(
                        ValueError, "orders violate board trading units"
                    ):
                        _run_release_stage(
                            round_spec=round_spec,
                            trade_date=self.trade_date,
                            paths=paths,
                            rules=rules,
                        )

                    self._assert_release_failed_closed(
                        paths,
                        round_spec.release_stage,
                        state_before,
                    )

    def test_release_rejects_invalid_quantity_or_side(self) -> None:
        invalid_cases = (
            ("fractional quantity", "order_number", "100.5", "must be integral"),
            ("infinite quantity", "order_number", "inf", "must be finite"),
            ("zero quantity", "order_number", "0", "must be positive"),
            ("negative quantity", "order_number", "-100", "must be positive"),
            (
                "unaligned quantity",
                "order_number",
                "150",
                "orders violate board trading units",
            ),
            ("invalid side", "side", "HOLD", "side must be BUY or SELL"),
        )
        for label, column, value, message in invalid_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as directory:
                    paths, rules = self._build_fixture(
                        Path(directory), MORNING_ROUND
                    )
                    order_path = paths["planned_orders_1035"]
                    orders = pd.read_csv(
                        order_path,
                        dtype={"order_number": "string", "side": "string"},
                    )
                    orders.loc[0, column] = value
                    self._write_csv(order_path, orders)
                    state_before = paths["state"].read_text(encoding="utf-8")

                    with self.assertRaisesRegex(ValueError, message):
                        _run_release_stage(
                            round_spec=MORNING_ROUND,
                            trade_date=self.trade_date,
                            paths=paths,
                            rules=rules,
                        )

                    self._assert_release_failed_closed(
                        paths, "1035", state_before
                    )

    def test_release_rejects_invalid_or_duplicate_order_symbols(self) -> None:
        invalid_cases = (
            ("invalid symbol", ["000001", "688001.SH"], "invalid symbols"),
            (
                "duplicate symbol",
                ["000001.SZ", "000001.SZ"],
                "duplicate symbols",
            ),
        )
        for label, symbols, message in invalid_cases:
            with self.subTest(case=label):
                with tempfile.TemporaryDirectory() as directory:
                    paths, rules = self._build_fixture(
                        Path(directory), MORNING_ROUND
                    )
                    order_path = paths["planned_orders_1035"]
                    orders = pd.read_csv(order_path)
                    orders["symbol"] = symbols
                    self._write_csv(order_path, orders)
                    state_before = paths["state"].read_text(encoding="utf-8")

                    with self.assertRaisesRegex(ValueError, message):
                        _run_release_stage(
                            round_spec=MORNING_ROUND,
                            trade_date=self.trade_date,
                            paths=paths,
                            rules=rules,
                        )

                    self._assert_release_failed_closed(
                        paths, "1035", state_before
                    )

    def test_release_rejects_orders_that_do_not_produce_locked_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths, rules = self._build_fixture(Path(directory), MORNING_ROUND)
            order_path = paths["planned_orders_1035"]
            orders = pd.read_csv(order_path)
            orders.loc[orders["symbol"].eq("000001.SZ"), "order_number"] = 200
            self._write_csv(order_path, orders)
            state_before = paths["state"].read_text(encoding="utf-8")

            with self.assertRaisesRegex(
                ValueError, "orders do not reconcile with locked target"
            ):
                _run_release_stage(
                    round_spec=MORNING_ROUND,
                    trade_date=self.trade_date,
                    paths=paths,
                    rules=rules,
                )

            self._assert_release_failed_closed(paths, "1035", state_before)

    def test_release_rejects_a_sale_above_the_previous_sellable_position(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths, rules = self._build_fixture(Path(directory), MORNING_ROUND)
            order_path = paths["planned_orders_1035"]
            orders = pd.read_csv(order_path)
            orders.loc[orders["symbol"].eq("000001.SZ"), "order_number"] = 300
            self._write_csv(order_path, orders)

            target_path = paths["planned_target_1035"]
            target = pd.read_csv(target_path)
            target.loc[target["symbol"].eq("000001.SZ"), "holding_number"] = 200
            self._write_csv(target_path, target)

            sellable_path = paths["planned_sellable_1035"]
            sellable = pd.read_csv(sellable_path)
            ordinary = sellable["symbol"].eq("000001.SZ")
            sellable.loc[ordinary, "holding_number"] = 200
            sellable.loc[ordinary, "sellable_number"] = 0
            sellable.loc[ordinary, "locked_number"] = 200
            self._write_csv(sellable_path, sellable)
            state_before = paths["state"].read_text(encoding="utf-8")

            with self.assertRaisesRegex(
                ValueError, "planned sale exceeds sellable shares: 000001.SZ"
            ):
                _run_release_stage(
                    round_spec=MORNING_ROUND,
                    trade_date=self.trade_date,
                    paths=paths,
                    rules=rules,
                )

            self._assert_release_failed_closed(paths, "1035", state_before)

    def test_release_rejects_locked_sellable_that_does_not_follow_t_plus_one(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths, rules = self._build_fixture(Path(directory), MORNING_ROUND)
            sellable_path = paths["planned_sellable_1035"]
            sellable = pd.read_csv(sellable_path)
            ordinary = sellable["symbol"].eq("000001.SZ")
            sellable.loc[ordinary, "sellable_number"] = 200
            sellable.loc[ordinary, "locked_number"] = 200
            self._write_csv(sellable_path, sellable)
            state_before = paths["state"].read_text(encoding="utf-8")

            with self.assertRaisesRegex(
                ValueError, r"locked sellable does not reconcile with T\+1"
            ):
                _run_release_stage(
                    round_spec=MORNING_ROUND,
                    trade_date=self.trade_date,
                    paths=paths,
                    rules=rules,
                )

            self._assert_release_failed_closed(paths, "1035", state_before)

    def test_release_accepts_semantically_valid_reordered_locked_files(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            paths, rules = self._build_fixture(Path(directory), MORNING_ROUND)
            for key in (
                "planned_target_1035",
                "planned_sellable_1035",
                "planned_orders_1035",
            ):
                frame = pd.read_csv(paths[key]).iloc[::-1].reset_index(drop=True)
                self._write_csv(paths[key], frame)

            audit = _run_release_stage(
                round_spec=MORNING_ROUND,
                trade_date=self.trade_date,
                paths=paths,
                rules=rules,
            )
            state = json.loads(paths["state"].read_text(encoding="utf-8"))
            published_orders = pd.read_csv(paths["orders_1035"])

        self.assertTrue(audit["published_from_locked_plan"])
        self.assertEqual(audit["stage"], "1035")
        self.assertEqual(state["completed_stages"], ["0930", "0936", "1035"])
        self.assertEqual(published_orders["symbol"].tolist()[0], "688001.SH")


if __name__ == "__main__":
    unittest.main()
