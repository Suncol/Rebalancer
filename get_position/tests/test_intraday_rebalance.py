from __future__ import annotations

import argparse
import json
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

import pandas as pd

from get_position.configuration import DEFAULT_CONFIG_PATH, load_config
from get_position.generate_initial_position import (
    allocate_initial_positions,
    build_limits,
)
from get_position.intraday_rebalance import (
    build_intraday_rules,
    load_target_position,
    load_timing_signal,
    plan_intraday_rebalance,
    plan_opening_restore,
    rank_signal,
    target_output,
)
from get_position.run_intraday_rebalance import (
    MORNING_ROUND,
    STAGE_EXECUTION_WINDOWS,
    _validate_round_state_contract,
    run,
)
from get_position.timing_provider import load_committed_timing_signal
from get_position.trading_units import TradingUnitPolicy


def _market(rows: list[tuple[str, int, int, str]]) -> pd.DataFrame:
    count = len(rows)
    return pd.DataFrame(
        {
            "symbol": [row[0] for row in rows],
            "price_cents": pd.Series([row[1] for row in rows], dtype="Int64"),
            "rank": [row[2] for row in rows],
            "signal": [float(count - row[2]) for row in rows],
            "is_excluded": [row[2] > count - 2 for row in rows],
            "industry": [row[3] for row in rows],
            "industry_match_count": [1] * count,
            "buy_eligible": [row[2] <= count - 2 for row in rows],
            "buy_allowed": [True] * count,
            "sell_allowed": [True] * count,
            "tradability_state": ["NORMAL"] * count,
            "tradability_reason": [""] * count,
        }
    )


def _write_committed_timing(
    *,
    position_root: Path,
    state_root: Path,
    audit_root: Path,
    trade_date: str,
    stage: str,
    target: str,
    raw: str,
    multiplier: str,
    signal_code: str,
    combined_state: str,
    mean_return: str = "0.001",
) -> tuple[Path, Path, Path]:
    position_root.mkdir(parents=True, exist_ok=True)
    state_root.mkdir(parents=True, exist_ok=True)
    audit_root.mkdir(parents=True, exist_ok=True)
    position_path = position_root / (trade_date + "_" + stage + "_timing.csv")
    state_path = state_root / (trade_date + ".json")
    audit_path = audit_root / (trade_date + "_" + stage + "_timing.json")
    position = {
        "stage": stage,
        "current_code": signal_code,
        "current_component": raw,
        "base_code": "NONE",
        "base_component": "0",
        "combined_state": combined_state,
        "raw_position": raw,
        "multiplier": multiplier,
        "target_position": target,
        "carry_forward_code": signal_code,
        "carry_forward_component": raw,
    }
    decision = {
        "code": signal_code,
        "threshold_bucket": signal_code,
        "component": raw,
    }
    section_name = "morning" if stage == "0936" else "afternoon"
    state = (
        json.loads(state_path.read_text(encoding="utf-8"))
        if state_path.is_file()
        else {"version": 1, "trade_date": trade_date}
    )
    state[section_name] = {
        "decision": decision,
        "mean_return": mean_return,
        "position": position,
        "audit": str(audit_path.resolve()),
    }
    if stage == "1310":
        state["carry_forward"] = {"code": signal_code, "component": raw}
    row = {
        "date": trade_date,
        "stage": stage,
        "target_exposure": target,
        "signal_code": signal_code,
        "combined_state": combined_state,
        "mean_return": mean_return,
        "raw_position": raw,
        "multiplier": multiplier,
    }
    audit = {
        "version": 1,
        "run_status": "ok",
        "trade_date": trade_date,
        "stage": stage,
        "decision": decision,
        "position": position,
        "return_calculation": {"mean_return": mean_return},
        "outputs": {
            "state": str(state_path.resolve()),
            "audit": str(audit_path.resolve()),
            "position": str(position_path.resolve()),
        },
    }
    pd.DataFrame([row]).to_csv(position_path, index=False)
    audit_path.write_text(json.dumps(audit), encoding="utf-8")
    state_path.write_text(json.dumps(state), encoding="utf-8")
    return position_path, state_path, audit_path


class TradingUnitTest(unittest.TestCase):
    def test_star_market_requires_two_hundred_shares(self) -> None:
        policy = TradingUnitPolicy()

        self.assertFalse(policy.is_valid_position("688001.SH", 100))
        self.assertTrue(policy.is_valid_position("688001.SH", 200))
        self.assertTrue(policy.is_valid_position("688001.SH", 300))
        self.assertTrue(policy.is_valid_position("600001.SH", 100))

    def test_initial_allocator_skips_a_one_hundred_share_star_position(self) -> None:
        policy = TradingUnitPolicy()
        limits = build_limits(
            capital="100000",
            invest_ratio="0.001",
            max_security_weight="0.001",
            max_industry_weight="1",
            trading_units=policy,
        )
        candidates = pd.DataFrame(
            {
                "symbol": ["688001.SH", "600001.SH"],
                "signal": [2.0, 1.0],
                "price_cents": [100, 100],
                "industry": ["Electronics", "Banks"],
            }
        )

        positions, _, _ = allocate_initial_positions(candidates, limits)

        self.assertEqual(positions["symbol"].tolist(), ["600001.SH"])
        self.assertEqual(positions["holding_number"].tolist(), [100])


class IntradayCoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rules = self._rules()

    @staticmethod
    def _rules(
        *,
        max_security_weight: str = "0.20",
        max_industry_weight: str = "1",
        max_stage_turnover_rate: str = "0.02",
        tolerance_rate: str = "0.005",
    ):
        return build_intraday_rules(
            capital="100000",
            max_security_weight=max_security_weight,
            max_industry_weight=max_industry_weight,
            lot_size=100,
            max_stage_turnover_rate=max_stage_turnover_rate,
            target_value_tolerance_peak_rate=tolerance_rate,
            excluded_bottom_count=2,
            trading_units=TradingUnitPolicy(),
        )

    @staticmethod
    def _base_market() -> pd.DataFrame:
        return _market(
            [
                ("000001.SZ", 100, 1, "Banks"),
                ("000002.SZ", 100, 2, "Media"),
                ("000003.SZ", 100, 3, "HealthCare"),
                ("000004.SZ", 100, 4, "Electronics"),
                ("000005.SZ", 100, 5, "Utilities"),
                ("000006.SZ", 100, 6, "Chemicals"),
            ]
        )

    @staticmethod
    def _empty_opening() -> pd.DataFrame:
        return pd.DataFrame(
            columns=["symbol", "holding_number", "sellable_number"]
        )

    def test_bottom_rank_count_and_tie_break_are_deterministic(self) -> None:
        signal = pd.DataFrame(
            {
                "symbol": [
                    "000005.SZ",
                    "000002.SZ",
                    "000001.SZ",
                    "000004.SZ",
                    "000003.SZ",
                ],
                "signal": [1.0, 3.0, 3.0, 2.0, 1.0],
            }
        )

        ranked = rank_signal(signal, excluded_bottom_count=2)

        self.assertEqual(
            ranked["symbol"].tolist(),
            ["000001.SZ", "000002.SZ", "000004.SZ", "000003.SZ", "000005.SZ"],
        )
        self.assertEqual(ranked.loc[ranked["is_excluded"], "rank"].tolist(), [4, 5])

    def test_opening_restore_caps_buy_and_records_unfilled_gap_only(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [20000],
                "sellable_number": [20000],
            }
        )

        plan = plan_opening_restore(
            opening,
            self._base_market(),
            Decimal("0.7"),
            self.rules,
            account_nominal_value_peak=Decimal("200000"),
            max_buy_peak_rate=Decimal("0.04"),
        )

        self.assertEqual(plan.metrics["requested_opening_buy"], 120000.0)
        self.assertEqual(plan.metrics["opening_buy_cap_value"], 8000.0)
        self.assertEqual(plan.metrics["actual_opening_buy"], 8000.0)
        self.assertEqual(plan.metrics["unfilled_opening_buy"], 112000.0)
        self.assertNotIn("deferred_opening_buy", plan.metrics)

    def test_opening_restore_buys_are_t_plus_one_locked(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [400],
                "sellable_number": [400],
            }
        )

        plan = plan_opening_restore(
            opening, self._base_market(), Decimal("0.005"), self.rules
        )

        self.assertEqual(set(plan.orders["side"]), {"BUY"})
        sellable = plan.final_sellable.set_index("symbol")
        bought = set(plan.final["symbol"]) - {"000006.SZ"}
        self.assertEqual(len(bought), 1)
        self.assertEqual(sellable.loc[bought.pop(), "sellable_number"], 0)

    def test_opening_restore_reduces_excess_worst_signal_first(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "000006.SZ"],
                "holding_number": [400, 400],
                "sellable_number": [400, 400],
            }
        )

        plan = plan_opening_restore(
            opening, self._base_market(), Decimal("0.006"), self.rules
        )

        self.assertEqual(set(plan.orders["side"]), {"SELL"})
        self.assertEqual(plan.orders.iloc[0]["symbol"], "000006.SZ")
        self.assertLessEqual(plan.metrics["final_exposure"], 0.006)

    def test_signal_is_maximized_inside_half_percent_target_band(self) -> None:
        plan = plan_intraday_rebalance(
            self._empty_opening(),
            self._base_market(),
            Decimal("0.10"),
            self.rules,
        )

        self.assertEqual(plan.metrics["theoretical_target_value"], 10000.0)
        self.assertEqual(plan.metrics["target_value_tolerance"], 500.0)
        self.assertEqual(plan.metrics["final_value"], 10500.0)
        self.assertTrue(plan.metrics["final_within_target_tolerance"])
        self.assertEqual(
            plan.metrics["optimization_objective"],
            "maximize_signal_within_target_tolerance",
        )
        final = plan.final.set_index("symbol")["holding_number"].to_dict()
        self.assertEqual(final, {"000001.SZ": 10500})

    def test_signal_selects_actual_net_direction_inside_target_band(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [10000],
                "sellable_number": [10000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.10"),
            self.rules,
        )

        self.assertEqual(plan.metrics["opening_value"], 10000.0)
        self.assertEqual(plan.metrics["theoretical_target_value"], 10000.0)
        self.assertEqual(plan.metrics["final_value"], 10500.0)
        self.assertEqual(plan.metrics["actual_net_exposure_increase"], 500.0)
        self.assertEqual(
            plan.metrics["optimization_direction_constraint"],
            "net_increase_or_flat",
        )
        self.assertEqual(
            plan.metrics["optimization_direction_selection_rule"],
            "maximize_signal_across_directions_within_target_tolerance",
        )
        self.assertEqual(
            plan.metrics["optimization_direction_attempts"],
            ["net_increase_or_flat", "net_reduction_or_flat"],
        )
        self.assertEqual(
            plan.metrics["optimization_direction_search"],
            "both_directions_current_value_inside_target_band",
        )
        self.assertLessEqual(
            plan.metrics["actual_phase1_exposure_change_value"],
            plan.metrics["actual_net_exposure_increase"] * 0.60,
        )
        self.assertLessEqual(plan.metrics["actual_phase1_sell"], 2000.0)
        self.assertLessEqual(plan.metrics["actual_phase2_sell"], 2000.0)

    def test_t_plus_one_unreachable_band_uses_closest_feasible_value(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [40000],
                "sellable_number": [10000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.20"),
            self.rules,
            phase1_exposure_change_fraction=Decimal("0.50"),
        )

        self.assertEqual(plan.metrics["final_value"], 30000.0)
        self.assertEqual(plan.metrics["final_target_gap"], 10000.0)
        self.assertFalse(plan.metrics["final_within_target_tolerance"])
        self.assertEqual(
            plan.metrics["optimization_objective"],
            "minimize_target_gap_then_maximize_signal",
        )
        self.assertEqual(plan.final_sellable["sellable_number"].sum(), 0)
        self.assertTrue(
            any("T+1 locked" in warning for warning in plan.warnings)
        )

    def test_morning_net_change_is_split_60_40_and_each_stage_has_two_percent_cap(
        self,
    ) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [4000],
                "sellable_number": [4000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.24"),
            self.rules,
            phase1_exposure_change_fraction=Decimal("0.60"),
        )

        total_change = plan.metrics["actual_net_exposure_increase"]
        self.assertEqual(
            plan.metrics["optimization_direction_attempts"],
            ["net_increase_or_flat"],
        )
        self.assertEqual(
            plan.metrics["optimization_direction_search"],
            "single_target_facing_direction",
        )
        self.assertGreaterEqual(plan.metrics["optimization_elapsed_seconds"], 0)
        self.assertLessEqual(
            plan.metrics["actual_phase1_exposure_change_value"],
            total_change * 0.60 + 1e-9,
        )
        self.assertEqual(
            plan.metrics["actual_phase1_exposure_change_value"]
            + plan.metrics["actual_phase2_exposure_change_value"],
            total_change,
        )
        self.assertLessEqual(plan.metrics["actual_phase1_sell"], 2000.0)
        self.assertLessEqual(plan.metrics["actual_phase2_sell"], 2000.0)
        self.assertEqual(
            plan.metrics["actual_phase1_replacement_turnover_value"], 2000.0
        )
        self.assertEqual(
            plan.metrics["actual_phase2_replacement_turnover_value"], 2000.0
        )

    def test_afternoon_net_reduction_is_split_50_50_with_independent_caps(
        self,
    ) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [40000],
                "sellable_number": [40000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.20"),
            self.rules,
            phase1_exposure_change_fraction=Decimal("0.50"),
            phase1_stage="1310",
            phase2_stage="1405",
        )

        total_change = plan.metrics["actual_net_exposure_reduction"]
        self.assertLessEqual(
            plan.metrics["actual_phase1_exposure_change_value"],
            total_change * 0.50 + 1e-9,
        )
        self.assertEqual(
            plan.metrics["actual_phase1_exposure_change_value"]
            + plan.metrics["actual_phase2_exposure_change_value"],
            total_change,
        )
        self.assertLessEqual(plan.metrics["actual_phase1_buy"], 2000.0)
        self.assertLessEqual(plan.metrics["actual_phase2_buy"], 2000.0)
        self.assertEqual(set(plan.phase1_orders["stage"]), {"1310"})
        self.assertEqual(set(plan.phase2_orders["stage"]), {"1405"})

    def test_whole_lot_split_is_conservatively_deferred_without_reversal(
        self,
    ) -> None:
        market = _market(
            [
                ("000001.SZ", 101, 1, "Banks"),
                ("000002.SZ", 137, 2, "Media"),
                ("000003.SZ", 211, 3, "HealthCare"),
                ("000004.SZ", 307, 4, "Electronics"),
                ("000005.SZ", 401, 5, "Utilities"),
                ("000006.SZ", 503, 6, "Chemicals"),
            ]
        )
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [500],
                "sellable_number": [500],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.01"),
            self.rules,
            phase1_exposure_change_fraction=Decimal("0.60"),
        )

        total = abs(plan.metrics["actual_exposure_delta_value"])
        self.assertLessEqual(
            plan.metrics["actual_phase1_exposure_change_value"],
            total * 0.60 + 1e-9,
        )
        all_orders = pd.concat([plan.phase1_orders, plan.phase2_orders])
        for symbol, group in all_orders.groupby("symbol"):
            self.assertEqual(
                len(set(group["side"])),
                1,
                msg="phase reversal for %s" % symbol,
            )

    def test_net_buy_direction_keeps_replacement_sell_cap(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [5000],
                "sellable_number": [5000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.10"),
            self.rules,
        )

        self.assertGreater(plan.metrics["actual_net_exposure_increase"], 0)
        self.assertLessEqual(plan.metrics["actual_phase1_sell"], 2000.0)
        self.assertLessEqual(plan.metrics["actual_phase2_sell"], 2000.0)

    def test_security_and_industry_caps_apply_to_final_signal_portfolio(
        self,
    ) -> None:
        rules = self._rules(
            max_security_weight="0.10",
            max_industry_weight="0.15",
        )
        market = _market(
            [
                ("000001.SZ", 100, 1, "Tech"),
                ("000002.SZ", 100, 2, "Tech"),
                ("000003.SZ", 100, 3, "Banks"),
                ("000004.SZ", 100, 4, "Media"),
                ("000005.SZ", 100, 5, "Utilities"),
                ("000006.SZ", 100, 6, "Chemicals"),
            ]
        )

        plan = plan_intraday_rebalance(
            self._empty_opening(),
            market,
            Decimal("0.30"),
            rules,
        )

        final = plan.final.merge(
            market[["symbol", "price_cents", "industry"]],
            on="symbol",
            validate="one_to_one",
        )
        final["value"] = final["holding_number"] * final["price_cents"]
        self.assertLessEqual(final["value"].max(), 1000000)
        self.assertTrue(
            final.groupby("industry")["value"].sum().le(1500000).all()
        )

    def test_inherited_security_cap_excess_is_not_bought_further(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000001.SZ"],
                "holding_number": [21000],
                "sellable_number": [21000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.25"),
            self.rules,
        )

        final = plan.final.set_index("symbol")["holding_number"]
        self.assertLessEqual(final["000001.SZ"], 21000)
        all_orders = pd.concat([plan.phase1_orders, plan.phase2_orders])
        buys = all_orders.loc[all_orders["side"].eq("BUY")]
        self.assertNotIn("000001.SZ", set(buys["symbol"]))
        self.assertEqual(
            plan.metrics["inherited_security_cap_excess_symbols"],
            ["000001.SZ"],
        )

    def test_limit_up_held_position_is_frozen_without_changing_t_plus_one(self) -> None:
        market = self._base_market()
        blocked = market["symbol"].eq("000006.SZ")
        market.loc[blocked, ["buy_allowed", "sell_allowed"]] = False
        market.loc[blocked, "tradability_state"] = "LIMIT_UP"
        market.loc[blocked, "tradability_reason"] = "limit_up"
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [5000],
                "sellable_number": [3000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.02"),
            self.rules,
        )

        self.assertEqual(
            plan.phase1.set_index("symbol").loc["000006.SZ", "holding_number"],
            5000,
        )
        self.assertEqual(
            plan.final.set_index("symbol").loc["000006.SZ", "holding_number"],
            5000,
        )
        self.assertEqual(len(plan.phase1_orders), 0)
        self.assertEqual(len(plan.phase2_orders), 0)
        self.assertEqual(
            plan.final_sellable.set_index("symbol").loc[
                "000006.SZ", "sellable_number"
            ],
            3000,
        )
        self.assertTrue(
            any("tradability_frozen_holdings" in warning for warning in plan.warnings)
        )

    def test_frozen_holding_only_relaxes_industry_cap_to_its_unavoidable_floor(self) -> None:
        market = self._base_market()
        market.loc[market["symbol"].eq("000001.SZ"), "industry"] = "Chemicals"
        blocked = market["symbol"].eq("000006.SZ")
        market.loc[blocked, ["buy_allowed", "sell_allowed"]] = False
        market.loc[blocked, "tradability_state"] = "HALTED"
        market.loc[blocked, "tradability_reason"] = "dynamic_halt_status"
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [15000],
                "sellable_number": [15000],
            }
        )
        rules = self._rules(max_industry_weight="0.10")

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.20"),
            rules,
        )

        final = plan.final.set_index("symbol")["holding_number"].to_dict()
        self.assertEqual(final["000006.SZ"], 15000)
        self.assertEqual(final.get("000001.SZ", 0), 0)
        self.assertLessEqual(
            sum(
                quantity
                for symbol, quantity in final.items()
                if market.set_index("symbol").loc[symbol, "industry"]
                == "Chemicals"
            ),
            15000,
        )

    def test_limit_down_held_position_may_sell_but_is_never_bought(self) -> None:
        market = self._base_market()
        limited = market["symbol"].eq("000006.SZ")
        market.loc[limited, "buy_allowed"] = False
        market.loc[limited, "sell_allowed"] = True
        market.loc[limited, "tradability_state"] = "LIMIT_DOWN"
        market.loc[limited, "tradability_reason"] = "limit_down"
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [5000],
                "sellable_number": [5000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.02"),
            self.rules,
        )

        final_quantity = int(
            plan.final.set_index("symbol")["holding_number"].to_dict().get(
                "000006.SZ", 0
            )
        )
        self.assertLess(final_quantity, 5000)
        orders = pd.concat(
            [plan.phase1_orders, plan.phase2_orders], ignore_index=True
        )
        selected = orders.loc[orders["symbol"].eq("000006.SZ")]
        self.assertGreater(len(selected), 0)
        self.assertEqual(set(selected["side"]), {"SELL"})
        self.assertTrue(
            any("limit_down_sell_planned" in warning for warning in plan.warnings)
        )

    def test_limit_down_position_is_not_forced_to_sell_when_target_keeps_it(self) -> None:
        market = self._base_market()
        limited = market["symbol"].eq("000001.SZ")
        market.loc[limited, "buy_allowed"] = False
        market.loc[limited, "sell_allowed"] = True
        market.loc[limited, "tradability_state"] = "LIMIT_DOWN"
        market.loc[limited, "tradability_reason"] = "limit_down"
        opening = pd.DataFrame(
            {
                "symbol": ["000001.SZ"],
                "holding_number": [2000],
                "sellable_number": [2000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.02"),
            self.rules,
        )

        self.assertEqual(
            plan.final.set_index("symbol").loc["000001.SZ", "holding_number"],
            2000,
        )
        self.assertNotIn(
            "000001.SZ",
            set(
                pd.concat([plan.phase1_orders, plan.phase2_orders], ignore_index=True)[
                    "symbol"
                ]
            ),
        )

    def test_star_market_orders_are_at_least_two_hundred_shares(self) -> None:
        market = _market(
            [
                ("688001.SH", 100, 1, "Electronics"),
                ("000002.SZ", 100, 2, "Media"),
                ("000003.SZ", 100, 3, "HealthCare"),
                ("000004.SZ", 100, 4, "Banks"),
                ("000005.SZ", 100, 5, "Utilities"),
                ("000006.SZ", 100, 6, "Chemicals"),
            ]
        )

        plan = plan_intraday_rebalance(
            self._empty_opening(),
            market,
            Decimal("0.008"),
            self.rules,
        )

        orders = pd.concat(
            [
                frame
                for frame in (plan.phase1_orders, plan.phase2_orders)
                if len(frame)
            ],
            ignore_index=True,
        )
        star_orders = orders.loc[orders["symbol"].eq("688001.SH")]
        self.assertGreater(len(star_orders), 0)
        self.assertTrue(star_orders["order_number"].ge(200).all())
        self.assertTrue(
            all(
                self.rules.trading_units.is_valid_position(
                    row.symbol, int(row.holding_number)
                )
                for row in plan.final.itertuples(index=False)
            )
        )

    def test_star_market_sales_are_not_split_into_one_hundred_share_orders(
        self,
    ) -> None:
        market = _market(
            [
                ("000001.SZ", 100, 1, "Banks"),
                ("000002.SZ", 100, 2, "Media"),
                ("000003.SZ", 100, 3, "HealthCare"),
                ("000004.SZ", 100, 4, "Utilities"),
                ("000005.SZ", 100, 5, "Chemicals"),
                ("688006.SH", 100, 6, "Electronics"),
            ]
        )
        opening = pd.DataFrame(
            {
                "symbol": ["688006.SH"],
                "holding_number": [400],
                "sellable_number": [400],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0"),
            self.rules,
        )

        orders = pd.concat(
            [
                frame
                for frame in (plan.phase1_orders, plan.phase2_orders)
                if len(frame)
            ],
            ignore_index=True,
        )
        star_sales = orders.loc[
            orders["symbol"].eq("688006.SH")
            & orders["side"].eq("SELL")
        ]
        self.assertEqual(star_sales["order_number"].sum(), 400)
        self.assertTrue(star_sales["order_number"].ge(200).all())

    def test_joint_stage_fallback_keeps_star_orders_legal(self) -> None:
        market = _market(
            [
                ("688001.SH", 146, 2, "A"),
                ("688002.SH", 84, 7, "B"),
                ("000003.SZ", 127, 4, "C"),
                ("000004.SZ", 313, 1, "D"),
                ("000005.SZ", 550, 8, "E"),
                ("000006.SZ", 309, 3, "F"),
                ("000007.SZ", 517, 6, "G"),
                ("000008.SZ", 521, 5, "H"),
            ]
        )
        opening = pd.DataFrame(
            {
                "symbol": [
                    "688001.SH",
                    "688002.SH",
                    "000003.SZ",
                    "000004.SZ",
                    "000005.SZ",
                    "000006.SZ",
                    "000007.SZ",
                    "000008.SZ",
                ],
                "holding_number": [4500, 4500, 4100, 1400, 3900, 1900, 4000, 4400],
                "sellable_number": [1600, 3300, 4000, 1300, 3000, 1800, 2200, 3300],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            market,
            Decimal("0.48"),
            self.rules,
            phase1_exposure_change_fraction=Decimal("0.50"),
        )

        self.assertTrue(plan.metrics["optimizer_joint_fallback_used"])
        self.assertTrue(plan.metrics["final_within_target_tolerance"])
        self.assertLessEqual(plan.metrics["final_target_gap"], 500.0)
        self.assertLessEqual(
            plan.metrics["actual_phase1_exposure_change_value"],
            plan.metrics["actual_net_exposure_reduction"] * 0.50,
        )
        self.assertLessEqual(
            plan.metrics["actual_phase1_replacement_turnover_value"], 2000.0
        )
        self.assertLessEqual(
            plan.metrics["actual_phase2_replacement_turnover_value"], 2000.0
        )
        orders = pd.concat(
            [
                frame
                for frame in (plan.phase1_orders, plan.phase2_orders)
                if len(frame)
            ],
            ignore_index=True,
        )
        star_orders = orders.loc[orders["symbol"].str.startswith(("688", "689"))]
        self.assertGreater(len(star_orders), 0)
        self.assertTrue(
            all(
                self.rules.trading_units.is_valid_order(
                    row.symbol, int(row.order_number)
                )
                for row in star_orders.itertuples(index=False)
            )
        )

    def test_timing_target_uses_nominal_peak_and_scale(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "holding_number": [20000, 20000, 20000],
                "sellable_number": [20000, 20000, 20000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.8"),
            self.rules,
            account_nominal_value_peak=Decimal("100000"),
            exposure_scale=Decimal("0.7"),
        )

        self.assertEqual(plan.metrics["theoretical_target_value"], 56000.0)
        self.assertEqual(plan.metrics["theoretical_target_exposure"], 0.56)
        self.assertGreaterEqual(plan.metrics["final_value"], 55500.0)
        self.assertLessEqual(plan.metrics["final_value"], 56500.0)

    def test_two_stage_orders_conserve_final_target_and_t_plus_one(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000005.SZ", "000006.SZ"],
                "holding_number": [2500, 2500],
                "sellable_number": [1000, 2500],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0.08"),
            self.rules,
        )

        shares = opening.set_index("symbol")["holding_number"].to_dict()
        for orders in (plan.phase1_orders, plan.phase2_orders):
            for row in orders.itertuples(index=False):
                sign = 1 if row.side == "BUY" else -1
                shares[row.symbol] = shares.get(row.symbol, 0) + (
                    sign * int(row.order_number)
                )
        expected = plan.final.set_index("symbol")["holding_number"].to_dict()
        self.assertEqual(
            {symbol: quantity for symbol, quantity in shares.items() if quantity},
            expected,
        )
        opening_sellable = opening.set_index("symbol")["sellable_number"].to_dict()
        sold: dict[str, int] = {}
        for orders in (plan.phase1_orders, plan.phase2_orders):
            for row in orders.loc[orders["side"].eq("SELL")].itertuples(index=False):
                sold[row.symbol] = sold.get(row.symbol, 0) + int(row.order_number)
        self.assertTrue(
            all(
                quantity <= opening_sellable.get(symbol, 0)
                for symbol, quantity in sold.items()
            )
        )

    def test_zero_target_remains_inside_declared_tolerance(self) -> None:
        opening = pd.DataFrame(
            {
                "symbol": ["000006.SZ"],
                "holding_number": [4000],
                "sellable_number": [4000],
            }
        )

        plan = plan_intraday_rebalance(
            opening,
            self._base_market(),
            Decimal("0"),
            self.rules,
        )

        self.assertLessEqual(plan.metrics["final_value"], 500.0)
        self.assertTrue(plan.metrics["final_within_target_tolerance"])
        output = target_output(
            plan.final,
            self._base_market(),
            pd.Timestamp("2026-08-10"),
            self.rules.capital_cents,
        )
        self.assertEqual(
            list(output.columns), ["symbol", "weight", "holding_number", "date"]
        )


class TimingSignalTest(unittest.TestCase):
    def test_committed_timing_requires_matching_csv_state_and_audit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            position, state, audit = _write_committed_timing(
                position_root=root / "positions",
                state_root=root / "state",
                audit_root=root / "audit",
                trade_date="20260810",
                stage="1310",
                target="0.68",
                raw="0.85",
                multiplier="0.8",
                signal_code="10",
                combined_state="01+10",
            )

            result = load_committed_timing_signal(
                position_path=position,
                state_path=state,
                audit_path=audit,
                trade_date=pd.Timestamp("2026-08-10"),
                stage="1310",
            )

            self.assertEqual(result.target_exposure, Decimal("0.68"))
            self.assertEqual(result.raw_position, Decimal("0.85"))
            frame = pd.read_csv(position, dtype="string")
            frame.loc[0, "target_exposure"] = "0.67"
            frame.to_csv(position, index=False)
            with self.assertRaisesRegex(ValueError, "raw_position \* multiplier"):
                load_committed_timing_signal(
                    position_path=position,
                    state_path=state,
                    audit_path=audit,
                    trade_date=pd.Timestamp("2026-08-10"),
                    stage="1310",
                )
            frame.loc[0, "target_exposure"] = "0.68"
            frame.to_csv(position, index=False)
            state_payload = json.loads(state.read_text(encoding="utf-8"))
            state_payload["afternoon"]["position"]["target_position"] = "0.67"
            state.write_text(json.dumps(state_payload), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "state position target_position"):
                load_committed_timing_signal(
                    position_path=position,
                    state_path=state,
                    audit_path=audit,
                    trade_date=pd.Timestamp("2026-08-10"),
                    stage="1310",
                )

    def test_file_placeholder_reads_exact_trade_date(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timing.csv"
            pd.DataFrame(
                {"date": [20260810], "target_exposure": [0.8]}
            ).to_csv(path, index=False)

            exposure = load_timing_signal(path, pd.Timestamp("2026-08-10"))

        self.assertEqual(exposure, Decimal("0.8"))

    def test_plain_text_timing_signal_must_be_a_singleton_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "timing_signal"
            path.write_text("0.8\n", encoding="utf-8")

            exposure = load_timing_signal(path, pd.Timestamp("2026-08-10"))

        self.assertEqual(exposure, Decimal("0.8"))

    def test_timing_config_is_not_misread_as_target_exposure(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ti_cofig"
            path.write_text(
                "00 -0.07047518 0.42\n"
                "01 -0.00616845 0.55\n"
                "10 -0.03478140 0.30\n"
                "11 -0.03012375 0.45\n"
                "0.8\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(ValueError, "only one singleton row"):
                load_timing_signal(path, pd.Timestamp("2026-08-10"))


class PositionInputTest(unittest.TestCase):
    def test_empty_target_uses_explicit_expected_date(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "zzq_portfolio_20260810.csv"
            pd.DataFrame(
                columns=["symbol", "weight", "holding_number", "date"]
            ).to_csv(path, index=False)

            target = load_target_position(
                path,
                trading_units=TradingUnitPolicy(),
                expected_date=pd.Timestamp("2026-08-10"),
            )

        self.assertEqual(len(target), 0)
        self.assertEqual(
            list(target.columns), ["symbol", "weight", "holding_number", "date"]
        )

class IntradayRunnerTest(unittest.TestCase):
    def test_release_rejects_locked_plan_from_an_incompatible_schedule(self):
        with self.assertRaisesRegex(ValueError, "incompatible morning schedule"):
            _validate_round_state_contract(
                {"planning_stage": "0936", "release_stage": "1036"},
                MORNING_ROUND,
            )

    def test_runner_caps_0930_and_replans_from_current_position_only(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_root = root / "target_position"
            order_root = root / "orders"
            signal_root = root / "signals"
            timing_root = root / "timing_positions"
            timing_state_root = root / "timing_state"
            timing_audit_root = root / "timing_audit"
            daily_root = root / "daily"
            output_root.mkdir()
            signal_root.mkdir()
            market_root = daily_root / "20260810"
            market_root.mkdir(parents=True)

            previous = output_root / "verified_position_20260810.csv"
            pd.DataFrame(
                {
                    "symbol": ["000001.SZ"],
                    "weight": [0.56],
                    "holding_number": [56000],
                    "date": [20260810],
                }
            ).to_csv(previous, index=False)
            pd.DataFrame(
                {
                    "date": [20260811],
                    "000001.SZ": [3.0],
                    "000002.SZ": [2.0],
                    "000003.SZ": [1.0],
                }
            ).to_csv(signal_root / "20260811_signal.csv", index=False)
            pd.DataFrame(
                {
                    "wind_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "mkt_equd.CLOSE_PRICE": [1.0, 1.0, 1.0],
                    "dy1d_exposure_sw21.Banks": [1, 0, 0],
                    "dy1d_exposure_sw21.Media": [0, 1, 0],
                    "dy1d_exposure_sw21.HealthCare": [0, 0, 1],
                }
            ).to_parquet(market_root / "tonglian.parquet", index=False)
            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260810",
                stage="1310",
                target="0.8",
                raw="1",
                multiplier="0.8",
                signal_code="11",
                combined_state="01+11",
            )
            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260811",
                stage="0936",
                target="1",
                raw="1",
                multiplier="1",
                signal_code="01",
                combined_state="11+01",
            )

            config = load_config(DEFAULT_CONFIG_PATH)
            config["portfolio"].update(
                {
                    "capital": 100000,
                    "account_nominal_value_peak": 100000,
                    "timing_exposure_scale": 0.7,
                    "max_security_weight": 0.5,
                    "max_industry_weight": 1,
                }
            )
            config["paths"]["signal_root"] = str(signal_root)
            config["paths"]["daily_his_root"] = str(daily_root)
            config["paths"]["output_root"] = str(output_root)
            config["intraday"].update(
                {
                    "timing_signal_root": str(timing_root),
                    "timing_state_root": str(timing_state_root),
                    "timing_audit_root": str(timing_audit_root),
                    "state_root": str(root / "state"),
                    "order_root": str(order_root),
                    "excluded_bottom_count": 1,
                }
            )
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            common = {
                "trade_date": "20260811",
                "config": config_path,
                "previous_position": previous,
                "signal": None,
                "timing_signal": None,
                "timing_state": None,
                "timing_audit": None,
                "previous_timing_signal": None,
                "previous_timing_state": None,
                "previous_timing_audit": None,
                "previous_raw_exposure": None,
                "market_date": None,
                "market_data": None,
                "price_mode": "reference_close",
                "output_root": None,
                "state_root": None,
                "order_root": None,
            }

            opening_audit = run(argparse.Namespace(stage="0930", **common))
            state_path = root / "state" / "20260811" / "state.json"
            opening_state = json.loads(state_path.read_text(encoding="utf-8"))

            self.assertEqual(opening_audit["opening_restore"]["buy_cap_value"], 4000.0)
            self.assertEqual(opening_audit["opening_restore"]["planned_buy_value"], 4000.0)
            self.assertEqual(opening_audit["opening_restore"]["unfilled_buy_value"], 10000.0)
            self.assertEqual(opening_audit["previous_timing"]["raw_position"], 1.0)
            self.assertEqual(opening_audit["previous_timing"]["multiplier"], 0.8)
            self.assertEqual(opening_state["version"], 4)
            self.assertIn("tradability_contract", opening_state)
            self.assertNotIn("planning_logic_version", opening_state)
            self.assertEqual(opening_state["opening_restore"]["unfilled_buy_cents"], 1000000)
            self.assertNotIn("deferred_buy_cents", opening_state["opening_restore"])

            config["intraday"]["tradability"][
                "max_observation_age_seconds"
            ] = 301
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "tradability policy or MDL source contract changed"
            ):
                run(argparse.Namespace(stage="0936", **common))
            config["intraday"]["tradability"][
                "max_observation_age_seconds"
            ] = 300
            config_path.write_text(json.dumps(config), encoding="utf-8")

            config["intraday"]["opening_restore_max_buy_peak_rate"] = 0.05
            config_path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "morning planning parameters changed after 0930"
            ):
                run(argparse.Namespace(stage="0936", **common))
            self.assertFalse(
                (output_root / "zzq_portfolio_20260811_0936_1035.csv").exists()
            )
            self.assertFalse(
                (root / "state" / "20260811" / "planned_orders_1035.csv").exists()
            )
            config["intraday"]["opening_restore_max_buy_peak_rate"] = "0.040"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            morning_audit = run(argparse.Namespace(stage="0936", **common))
            phase1_orders = pd.read_csv(
                order_root / "zzq_portfolio_20260811_0936_1035_orders.csv"
            )
            locked_phase2_orders = pd.read_csv(
                root / "state" / "20260811" / "planned_orders_1035.csv"
            )

            self.assertNotIn("deferred_opening_restore", morning_audit)
            self.assertTrue(
                morning_audit["assumptions"][
                    "opening_restore_shortfall_is_not_carried"
                ]
            )
            self.assertEqual(
                morning_audit["assumptions"][
                    "phase1_exposure_change_fraction"
                ],
                0.6,
            )
            phase1_net = (
                phase1_orders.loc[
                    phase1_orders["side"].eq("BUY"), "notional"
                ].sum()
                - phase1_orders.loc[
                    phase1_orders["side"].eq("SELL"), "notional"
                ].sum()
            )
            phase2_net = (
                locked_phase2_orders.loc[
                    locked_phase2_orders["side"].eq("BUY"), "notional"
                ].sum()
                - locked_phase2_orders.loc[
                    locked_phase2_orders["side"].eq("SELL"), "notional"
                ].sum()
            )
            self.assertLessEqual(phase1_net, (phase1_net + phase2_net) * 0.6)

            release_audit = run(argparse.Namespace(stage="1035", **common))
            released_phase2_orders = pd.read_csv(
                order_root / "zzq_portfolio_20260811_1035_1130_orders.csv"
            )
            final_target = pd.read_csv(
                output_root / "zzq_portfolio_20260811_1035_1130.csv"
            )

        self.assertTrue(release_audit["published_from_locked_plan"])
        self.assertTrue(locked_phase2_orders.equals(released_phase2_orders))
        self.assertGreaterEqual(final_target["weight"].sum(), 0.695)
        self.assertAlmostEqual(final_target["weight"].sum(), 0.7)

    def test_five_stage_state_machine_and_next_session_use_committed_1405_target(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_root = root / "target_position"
            order_root = root / "orders"
            signal_root = root / "signals"
            timing_root = root / "timing_positions"
            timing_state_root = root / "timing_state"
            timing_audit_root = root / "timing_audit"
            daily_root = root / "daily"
            output_root.mkdir()
            signal_root.mkdir()
            market_root = daily_root / "20260810"
            market_root.mkdir(parents=True)

            previous = output_root / "zzq_portfolio_20260810.csv"
            pd.DataFrame(
                {
                    "symbol": ["000003.SZ"],
                    "weight": [0.004],
                    "holding_number": [400],
                    "date": [20260810],
                }
            ).to_csv(previous, index=False)
            pd.DataFrame(
                {
                    "date": [20260811, 20260812],
                    "000001.SZ": [3.0, 3.0],
                    "000002.SZ": [2.0, 2.0],
                    "000003.SZ": [1.0, 1.0],
                }
            ).iloc[[0]].to_csv(signal_root / "20260811_signal.csv", index=False)
            pd.DataFrame(
                {
                    "date": [20260812],
                    "000001.SZ": [3.0],
                    "000002.SZ": [2.0],
                    "000003.SZ": [1.0],
                }
            ).to_csv(signal_root / "20260812_signal.csv", index=False)
            pd.DataFrame(
                {
                    "": ["000001", "000002", "000003", "600000"],
                    "total rank": [1.0, 0.8, 0.6, float("nan")],
                    "cmv": [1000, 900, 800, 700],
                }
            ).to_csv(
                signal_root
                / "2026-08-11_signal_noon_type0_basic_risk_control.csv",
                index=False,
            )
            market = pd.DataFrame(
                {
                    "wind_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "mkt_equd.CLOSE_PRICE": [1.0, 1.0, 1.0],
                    "dy1d_exposure_sw21.Banks": [1, 0, 0],
                    "dy1d_exposure_sw21.Media": [0, 1, 0],
                    "dy1d_exposure_sw21.HealthCare": [0, 0, 1],
                }
            )
            market.to_parquet(market_root / "tonglian.parquet", index=False)
            next_market_root = daily_root / "20260811"
            next_market_root.mkdir(parents=True)
            market.to_parquet(next_market_root / "tonglian.parquet", index=False)

            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260810",
                stage="0936",
                target="0.5",
                raw="0.5",
                multiplier="1",
                signal_code="01",
                combined_state="01",
            )
            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260810",
                stage="1310",
                target="0.008",
                raw="0.01",
                multiplier="0.8",
                signal_code="10",
                combined_state="01+10",
            )
            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260811",
                stage="0936",
                target="0.01",
                raw="0.01",
                multiplier="1",
                signal_code="00",
                combined_state="10+00",
            )

            config = load_config(DEFAULT_CONFIG_PATH)
            config["portfolio"]["capital"] = 100000
            config["portfolio"]["account_nominal_value_peak"] = 100000
            config["paths"]["signal_root"] = str(signal_root)
            config["paths"]["daily_his_root"] = str(daily_root)
            config["paths"]["output_root"] = str(output_root)
            config["intraday"]["timing_signal_root"] = str(timing_root)
            config["intraday"]["timing_state_root"] = str(timing_state_root)
            config["intraday"]["timing_audit_root"] = str(timing_audit_root)
            config["intraday"]["state_root"] = str(root / "state")
            config["intraday"]["order_root"] = str(order_root)
            config["intraday"]["excluded_bottom_count"] = 1
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")

            common = {
                "trade_date": "20260811",
                "config": config_path,
                "previous_position": None,
                "signal": None,
                "timing_signal": None,
                "timing_state": None,
                "timing_audit": None,
                "previous_timing_signal": None,
                "previous_timing_state": None,
                "previous_timing_audit": None,
                "previous_raw_exposure": None,
                "market_date": None,
                "market_data": None,
                "price_mode": "reference_close",
                "output_root": None,
                "state_root": None,
                "order_root": None,
            }
            run(argparse.Namespace(stage="0930", **common))
            stage_sellable_0930 = pd.read_csv(
                output_root / "zzq_portfolio_20260811_0930_0936_sellable.csv"
            )
            self.assertEqual(set(stage_sellable_0930["stage"]), {930})
            self.assertEqual(stage_sellable_0930["holding_number"].sum(), 700)
            self.assertEqual(stage_sellable_0930["sellable_number"].sum(), 400)
            self.assertEqual(stage_sellable_0930["locked_number"].sum(), 300)
            stage_orders_0930 = pd.read_csv(
                order_root / "zzq_portfolio_20260811_0930_0936_orders.csv"
            )
            self.assertEqual(set(stage_orders_0930["side"]), {"BUY"})
            self.assertEqual(
                set(stage_orders_0930["reason"]), {"opening_multiplier_restore"}
            )
            opening_buys = set(stage_orders_0930["symbol"])

            run(argparse.Namespace(stage="0936", **common))
            stage_target_0936 = pd.read_csv(
                output_root / "zzq_portfolio_20260811_0936_1035.csv"
            )
            retry_audit = run(argparse.Namespace(stage="0936", **common))
            morning_sells = pd.read_csv(
                order_root / "zzq_portfolio_20260811_0936_1035_orders.csv"
            )
            morning_sells = set(
                morning_sells.loc[morning_sells["side"].eq("SELL"), "symbol"]
            )
            self.assertTrue(opening_buys.isdisjoint(morning_sells))
            run(argparse.Namespace(stage="1035", **common))
            stage_target_1035 = pd.read_csv(
                output_root / "zzq_portfolio_20260811_1035_1130.csv"
            )
            stage_target_0936_after_1035 = pd.read_csv(
                output_root / "zzq_portfolio_20260811_0936_1035.csv"
            )

            _write_committed_timing(
                position_root=timing_root,
                state_root=timing_state_root,
                audit_root=timing_audit_root,
                trade_date="20260811",
                stage="1310",
                target="0.006",
                raw="0.0075",
                multiplier="0.8",
                signal_code="10",
                combined_state="00+10",
            )
            afternoon_audit = run(argparse.Namespace(stage="1310", **common))
            run(argparse.Namespace(stage="1405", **common))
            stage_target_1405 = pd.read_csv(
                output_root / "zzq_portfolio_20260811_1405_1455.csv"
            )
            state = json.loads(
                (root / "state" / "20260811" / "state.json").read_text(
                    encoding="utf-8"
                )
            )

            for stage in ("0930", "0936", "1035", "1310", "1405"):
                window = "%s_%s" % STAGE_EXECUTION_WINDOWS[stage]
                stem = "zzq_portfolio_20260811_%s" % window
                self.assertTrue((output_root / (stem + ".csv")).is_file())
                self.assertTrue(
                    (output_root / (stem + "_sellable.csv")).is_file()
                )
                self.assertTrue((output_root / (stem + "_audit.json")).is_file())
                self.assertTrue((order_root / (stem + "_orders.csv")).is_file())
                stage_audit = json.loads(
                    (output_root / (stem + "_audit.json")).read_text(
                        encoding="utf-8"
                    )
                )
                self.assertEqual(
                    stage_audit["execution_window"]["filename_suffix"], window
                )
            self.assertFalse(
                (output_root / "zzq_portfolio_20260811.csv").exists()
            )

            pd.DataFrame(
                {
                    "symbol": ["000099.SZ"],
                    "weight": [0.001],
                    "holding_number": [100],
                    "date": [20260811],
                }
            ).to_csv(output_root / "zzq_portfolio_20260811.csv", index=False)
            next_day = {**common, "trade_date": "20260812"}
            next_audit = run(argparse.Namespace(stage="0930", **next_day))
            next_target_0930 = pd.read_csv(
                output_root / "zzq_portfolio_20260812_0930_0936.csv"
            )

        self.assertEqual(
            state["completed_stages"], ["0930", "0936", "1035", "1310", "1405"]
        )
        self.assertEqual(state["version"], 4)
        self.assertNotIn("planning_logic_version", state)
        self.assertEqual(
            retry_audit["invocation_status"], "no_op_already_completed"
        )
        self.assertTrue(stage_target_0936.equals(stage_target_0936_after_1035))
        self.assertEqual(
            stage_target_1035["weight"].sum(),
            state["rounds"]["morning"]["final_exposure"],
        )
        self.assertEqual(
            afternoon_audit["assumptions"][
                "phase1_exposure_change_fraction"
            ],
            0.5,
        )
        self.assertEqual(
            state["rounds"]["afternoon"][
                "phase1_exposure_change_fraction"
            ],
            0.5,
        )
        self.assertTrue(
            afternoon_audit["sources"]["signal"]["path"].endswith(
                "signals/2026-08-11_signal_noon_type0_basic_risk_control.csv"
            )
        )
        self.assertEqual(afternoon_audit["filters"]["finite_signals"], 3)
        self.assertTrue(
            state["stock_signal"]["path"].endswith("signals/20260811_signal.csv")
        )
        self.assertEqual(
            state["afternoon_stock_signal"],
            afternoon_audit["sources"]["signal"],
        )
        self.assertEqual(
            next_audit["assumptions"]["opening_position_source"],
            "previous_session_1405",
        )
        self.assertTrue(
            next_audit["sources"]["previous_target"]["path"].endswith(
                "target_position/zzq_portfolio_20260811_1405_1455.csv"
            )
        )
        self.assertFalse(
            next_audit["sources"]["previous_target"]["path"].endswith(
                "target_position/zzq_portfolio_20260811.csv"
            )
        )
        self.assertEqual(next_audit["metrics"]["requested_timing_exposure"], 0.0075)
        self.assertEqual(next_audit["metrics"]["timing_exposure_scale"], 0.7)
        self.assertEqual(next_audit["metrics"]["restore_target_value"], 525.0)
        self.assertLessEqual(
            next_audit["metrics"]["final_value"],
            next_audit["metrics"]["restore_target_value"],
        )
        self.assertEqual(
            next_target_0930["weight"].sum(),
            next_audit["metrics"]["final_exposure"],
        )

    def test_limit_down_sell_is_locked_at_both_planning_stages_and_released_without_mdl(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output_root = root / "target_position"
            order_root = root / "orders"
            signal_root = root / "signals"
            timing_root = root / "timing_positions"
            timing_state_root = root / "timing_state"
            timing_audit_root = root / "timing_audit"
            daily_root = root / "daily"
            mdl_root = root / "mdl"
            output_root.mkdir()
            signal_root.mkdir()
            market_root = daily_root / "20260810"
            market_root.mkdir(parents=True)
            mdl_day = mdl_root / "20260811"
            mdl_day.mkdir(parents=True)

            previous = output_root / "verified_position_20260810.csv"
            pd.DataFrame(
                {
                    "symbol": ["000003.SZ"],
                    "weight": [0.05],
                    "holding_number": [5000],
                    "date": [20260810],
                }
            ).to_csv(previous, index=False)
            pd.DataFrame(
                {
                    "date": [20260811],
                    "000001.SZ": [3.0],
                    "000002.SZ": [2.0],
                    "000003.SZ": [1.0],
                }
            ).to_csv(signal_root / "20260811_signal.csv", index=False)
            pd.DataFrame(
                {
                    "": ["000001", "000002", "000003"],
                    "total rank": [3.0, 2.0, 1.0],
                    "cmv": [1000, 900, 800],
                }
            ).to_csv(
                signal_root
                / "2026-08-11_signal_noon_type0_basic_risk_control.csv",
                index=False,
            )
            pd.DataFrame(
                {
                    "wind_code": ["000001.SZ", "000002.SZ", "000003.SZ"],
                    "mkt_equd.CLOSE_PRICE": [1.0, 1.0, 1.0],
                    "dy1d_exposure_sw21.Banks": [1, 0, 0],
                    "dy1d_exposure_sw21.Media": [0, 1, 0],
                    "dy1d_exposure_sw21.HealthCare": [0, 0, 1],
                }
            ).to_parquet(market_root / "tonglian.parquet", index=False)

            for timing_date, stage, target in (
                ("20260810", "1310", "0.05"),
                ("20260811", "0936", "0.02"),
                ("20260811", "1310", "0.01"),
            ):
                _write_committed_timing(
                    position_root=timing_root,
                    state_root=timing_state_root,
                    audit_root=timing_audit_root,
                    trade_date=timing_date,
                    stage=stage,
                    target=target,
                    raw=target,
                    multiplier="1",
                    signal_code="10" if stage == "1310" else "00",
                    combined_state="00+10" if stage == "1310" else "10+00",
                )

            config = load_config(DEFAULT_CONFIG_PATH)
            config["portfolio"].update(
                {
                    "capital": 100000,
                    "account_nominal_value_peak": 100000,
                    "timing_exposure_scale": 1,
                    "max_security_weight": 1,
                    "max_industry_weight": 1,
                }
            )
            config["paths"].update(
                {
                    "signal_root": str(signal_root),
                    "daily_his_root": str(daily_root),
                    "output_root": str(output_root),
                }
            )
            config["price"]["current"]["backup_root"] = str(mdl_root)
            config["intraday"].update(
                {
                    "timing_signal_root": str(timing_root),
                    "timing_state_root": str(timing_state_root),
                    "timing_audit_root": str(timing_audit_root),
                    "state_root": str(root / "state"),
                    "order_root": str(order_root),
                    "excluded_bottom_count": 1,
                    "target_value_tolerance_peak_rate": 0,
                    "max_stage_turnover_rate": 0,
                }
            )
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config), encoding="utf-8")
            common = {
                "trade_date": "20260811",
                "config": config_path,
                "previous_position": previous,
                "signal": None,
                "timing_signal": None,
                "timing_state": None,
                "timing_audit": None,
                "previous_timing_signal": None,
                "previous_timing_state": None,
                "previous_timing_audit": None,
                "previous_raw_exposure": None,
                "market_date": None,
                "market_data": None,
                "price_mode": "reference_close",
                "output_root": None,
                "state_root": None,
                "order_root": None,
            }

            def write_limit_down_snapshot(update_time: str) -> Path:
                path = mdl_day / "mdl_6_28_0.csv"
                rows = []
                for sequence, symbol in enumerate(
                    ("000001", "000002", "000003"), start=1
                ):
                    low = "1.00" if symbol == "000003" else "0.50"
                    rows.append(
                        "%s,010,%s,102,T0,1.00,1.50,%s,%s,%d"
                        % (update_time, symbol, low, update_time, sequence)
                    )
                path.write_text(
                    "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,"
                    "TradingPhaseCode,LastPrice,HighLimitPrice,LowLimitPrice,"
                    "LocalTime,SeqNo\n"
                    + "\n".join(rows)
                    + "\n",
                    encoding="utf-8",
                )
                return path

            run(argparse.Namespace(stage="0930", **common))
            morning_mdl = write_limit_down_snapshot("09:35:59.000")
            morning_audit = run(argparse.Namespace(stage="0936", **common))
            morning_locked_path = (
                root / "state" / "20260811" / "planned_orders_1035.csv"
            )
            morning_locked = pd.read_csv(morning_locked_path)
            morning_locked_bytes = morning_locked_path.read_bytes()
            morning_mdl.unlink()
            morning_release = run(argparse.Namespace(stage="1035", **common))
            morning_locked_after = morning_locked_path.read_bytes()
            morning_published = pd.read_csv(
                order_root / "zzq_portfolio_20260811_1035_1130_orders.csv"
            )
            morning_sellable = pd.read_csv(
                output_root / "zzq_portfolio_20260811_1035_1130_sellable.csv"
            )

            afternoon_mdl = write_limit_down_snapshot("13:09:00.000")
            afternoon_audit = run(argparse.Namespace(stage="1310", **common))
            afternoon_locked_path = (
                root / "state" / "20260811" / "planned_orders_1405.csv"
            )
            afternoon_locked = pd.read_csv(afternoon_locked_path)
            afternoon_locked_bytes = afternoon_locked_path.read_bytes()
            afternoon_mdl.unlink()
            afternoon_release = run(argparse.Namespace(stage="1405", **common))
            afternoon_locked_after = afternoon_locked_path.read_bytes()
            afternoon_published = pd.read_csv(
                order_root / "zzq_portfolio_20260811_1405_1455_orders.csv"
            )

        for audit in (morning_audit, afternoon_audit):
            self.assertTrue(
                any("limit_down_sell_planned" in item for item in audit["warnings"])
            )
            self.assertEqual(
                audit["tradability"]["state_counts"]["LIMIT_DOWN"], 1
            )
        self.assertEqual(set(morning_locked["side"]), {"SELL"})
        self.assertEqual(set(morning_locked["symbol"]), {"000003.SZ"})
        self.assertEqual(
            set(morning_locked["reason"]), {"limit_down_normal_sell"}
        )
        self.assertTrue(morning_locked.equals(morning_published))
        self.assertGreater(
            int(
                morning_sellable.set_index("symbol").loc[
                    "000003.SZ", "sellable_number"
                ]
            ),
            0,
        )
        self.assertTrue(afternoon_locked.equals(afternoon_published))
        self.assertEqual(set(afternoon_locked["side"]), {"SELL"})
        self.assertEqual(set(afternoon_locked["symbol"]), {"000003.SZ"})
        self.assertEqual(morning_locked_after, morning_locked_bytes)
        self.assertEqual(afternoon_locked_after, afternoon_locked_bytes)
        self.assertTrue(morning_release["published_from_locked_plan"])
        self.assertTrue(afternoon_release["published_from_locked_plan"])


if __name__ == "__main__":
    unittest.main()
