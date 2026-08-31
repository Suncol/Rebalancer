from __future__ import annotations

import json
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence, Tuple

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from fake_portfolio.accounting import run_accounting
from fake_portfolio.configuration import (
    CostConfig,
    FakePortfolioConfig,
    Level2Config,
    parse_time_ms,
)
from fake_portfolio.cost_basis import (
    CostBasisLedger,
    load_previous_cost_basis,
    replay_cost_basis_history,
)
from fake_portfolio.level2 import TradeSeries
from fake_portfolio.output import publish_accounting_result


EVENT_METADATA = {
    b"schema_name": b"canonical_mdl_events",
    b"schema_version": b"4",
    b"price_scale": b"10000",
    b"qty_scale": b"1",
    b"amount_scale": b"10000",
}


def _time_ms(value: str) -> int:
    return parse_time_ms(value, "test time")


class FakePortfolioTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        (self.root / "target_position").mkdir()
        (self.root / "state").mkdir()
        (self.root / "level2").mkdir()
        (self.root / "data").mkdir()
        source_path = self.root / "fake_config.json"
        position_path = self.root / "position_config.json"
        source_path.write_text("{}\n", encoding="utf-8")
        position_path.write_text("{}\n", encoding="utf-8")
        self.capital_p4 = 10000 * 10000
        self.config = FakePortfolioConfig(
            source_path=source_path,
            repository_root=self.root,
            position_config_path=position_path,
            target_root=self.root / "target_position",
            state_root=self.root / "state",
            data_root=self.root / "data",
            record_root=self.root / "record",
            initial_filename_template="zzq_portfolio_{signal_date}.csv",
            stage_filename_template="zzq_portfolio_{trade_date}_{window}.csv",
            capital_p4=self.capital_p4,
            bootstrap_start_ms=_time_ms("09:30:00.000"),
            bootstrap_target_ms=_time_ms("09:35:00.000"),
            level2=Level2Config(
                root=self.root / "level2",
                schema_name="canonical_mdl_events",
                schema_version="4",
                price_scale=10000,
                quantity_scale=1,
                amount_scale=10000,
                allow_reference_price_fallback=True,
            ),
            costs=CostConfig(
                commission_rate=Decimal(0),
                minimum_commission_p4=0,
                sell_stamp_duty_rate=Decimal(0),
                transfer_fee_rate=Decimal(0),
            ),
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write_target(
        self,
        date: str,
        holdings: Mapping[str, Tuple[int, int]],
        *,
        window: str | None = None,
    ) -> Path:
        filename = (
            f"zzq_portfolio_{date}.csv"
            if window is None
            else f"zzq_portfolio_{date}_{window}.csv"
        )
        rows = []
        for symbol, (quantity, reference_price_p4) in holdings.items():
            weight = (
                Decimal(quantity * reference_price_p4) / Decimal(self.capital_p4)
            )
            rows.append(
                {
                    "symbol": symbol,
                    "weight": format(weight, ".8f"),
                    "holding_number": quantity,
                    "date": date,
                }
            )
        path = self.config.target_root / filename
        pd.DataFrame(
            rows, columns=["symbol", "weight", "holding_number", "date"]
        ).to_csv(path, index=False)
        return path

    def _write_sellable(
        self,
        target_path: Path,
        date: str,
        stage: str,
        holdings: Mapping[str, Tuple[int, int]],
    ) -> Path:
        rows = []
        for symbol, (quantity, available) in holdings.items():
            rows.append(
                {
                    "symbol": symbol,
                    "holding_number": quantity,
                    "sellable_number": available,
                    "locked_number": quantity - available,
                    "date": date,
                    "stage": stage,
                }
            )
        path = target_path.with_name(target_path.stem + "_sellable.csv")
        pd.DataFrame(
            rows,
            columns=[
                "symbol",
                "holding_number",
                "sellable_number",
                "locked_number",
                "date",
                "stage",
            ],
        ).to_csv(path, index=False)
        return path

    def _write_level2(
        self,
        date: str,
        events: Mapping[str, Sequence[Tuple[str, int, int]]],
    ) -> None:
        date_root = self.config.level2.root / date
        date_root.mkdir()
        for symbol, trades in events.items():
            symbol_root = date_root / symbol
            symbol_root.mkdir()
            rows = list(trades)
            table = pa.table(
                {
                    "RecordType": pa.array([2] * len(rows), type=pa.uint8()),
                    "EventSeqNo": pa.array(
                        list(range(1, len(rows) + 1)), type=pa.int64()
                    ),
                    "EventTime": pa.array(
                        [_time_ms(item[0]) for item in rows], type=pa.time32("ms")
                    ),
                    "Price": pa.array([item[1] for item in rows], type=pa.int64()),
                    "Qty": pa.array([item[2] for item in rows], type=pa.int64()),
                    "Amount": pa.array(
                        [item[1] * item[2] for item in rows], type=pa.int64()
                    ),
                }
            ).replace_schema_metadata(EVENT_METADATA)
            path = symbol_root / "events.parquet"
            pq.write_table(table, path)

    def _write_events_manifest(
        self, date: str, symbols: Sequence[str]
    ) -> Path:
        date_root = self.config.level2.root / date
        date_root.mkdir(exist_ok=True)
        path = date_root / "_events_manifest.json"
        path.write_text(
            json.dumps(
                {
                    "schema_version": int(self.config.level2.schema_version),
                    "trading_date": date,
                    "results": [
                        {
                            "symbol": symbol,
                            "events_path": str(
                                date_root / symbol / "events.parquet"
                            ),
                        }
                        for symbol in symbols
                    ],
                }
            ),
            encoding="utf-8",
        )
        return path

    def _write_intraday_targets(
        self,
        date: str,
        definitions: Mapping[
            str, Tuple[Mapping[str, Tuple[int, int]], Mapping[str, Tuple[int, int]]]
        ],
    ) -> None:
        windows = {
            "0930": "0930_0936",
            "0936": "0936_1035",
            "1035": "1035_1130",
            "1310": "1310_1405",
            "1405": "1405_1455",
        }
        for stage, window in windows.items():
            target_holdings, sellable_holdings = definitions[stage]
            path = self._write_target(date, target_holdings, window=window)
            self._write_sellable(path, date, stage, sellable_holdings)
        state_root = self.config.state_root / date
        state_root.mkdir()
        (state_root / "state.json").write_text(
            json.dumps(
                {
                    "trade_date": date,
                    "completed_stages": ["0930", "0936", "1035", "1310", "1405"],
                }
            ),
            encoding="utf-8",
        )

    def test_bootstrap_reaches_unsuffixed_target_and_locks_all_shares(self) -> None:
        date = "20260810"
        self._write_target(date, {"000001.SZ": (100, 100000)})
        self._write_level2(
            date,
            {
                "000001.SZ": [
                    ("09:30:00.000", 100000, 100),
                    ("09:34:00.000", 120000, 100),
                    ("14:59:00.000", 130000, 100),
                ]
            },
        )

        result = run_accounting(self.config, date)

        self.assertFalse(
            (self.config.level2.root / date / "_events_manifest.json").exists()
        )
        self.assertEqual(result.mode, "bootstrap")
        self.assertEqual(len(result.fills), 1)
        fill = result.fills.iloc[0]
        self.assertEqual(fill["estimated_fill_number"], 100)
        self.assertAlmostEqual(fill["fill_price"], 11.0)
        final = result.final_positions.iloc[0]
        self.assertEqual(final["holding_number"], 100)
        self.assertEqual(final["sellable_number"], 0)
        self.assertEqual(final["locked_number"], 100)
        self.assertEqual(result.summary["closing"]["cash"], 8900.0)
        self.assertEqual(result.summary["closing"]["position_notional"], 1300.0)
        self.assertEqual(result.summary["performance"]["net_pnl"], 200.0)
        self.assertEqual(result.summary["performance"]["realized_pnl"], 0.0)
        self.assertEqual(result.summary["closing"]["unrealized_pnl"], 200.0)
        self.assertEqual(result.summary["schema_version"], 2)
        self.assertEqual(
            result.audit["accounting_contract"]["cost_basis_method"],
            "moving_weighted_average",
        )
        self.assertTrue(
            result.audit["reconciliation"][
                "daily_pnl_equals_realized_plus_unrealized_change"
            ]
        )
        self.assertEqual(final["cost_basis_p4"], 11000000)
        self.assertEqual(final["unrealized_pnl_p4"], 2000000)
        internal_position = result.cost_basis_state["positions"][0]
        self.assertEqual(internal_position["gross_basis_p4"], 11000000)
        self.assertEqual(internal_position["net_basis_p4"], 11000000)
        forbidden_public_fragments = (
            "gross_cost_basis",
            "net_cost_basis",
            "realized_gross",
            "realized_net",
            "unrealized_gross",
            "unrealized_net",
        )
        public_names = set().union(
            result.fills.columns,
            result.timeline.columns,
            result.final_positions.columns,
            result.symbol_pnl.columns,
            result.summary["opening"],
            result.summary["trading"],
            result.summary["closing"],
            result.summary["performance"],
            result.summary["raw"],
        )
        self.assertFalse(
            any(
                fragment in str(name)
                for name in public_names
                for fragment in forbidden_public_fragments
            )
        )
        close_timeline = result.timeline.iloc[-1]
        self.assertEqual(close_timeline["realized_pnl_p4"], 0)
        self.assertEqual(close_timeline["unrealized_pnl_p4"], 2000000)
        self.assertEqual(close_timeline["pnl_p4"], 2000000)

        status, output = publish_accounting_result(result, self.config)
        self.assertEqual(status, "published")
        self.assertTrue((output / "zzq_portfolio_20260810_estimated.csv").is_file())
        self.assertTrue((output / "symbol_pnl.csv").is_file())
        self.assertTrue((self.config.data_root / "daily_account.csv").is_file())
        account = pd.read_csv(self.config.data_root / "daily_account.csv")
        self.assertEqual(account.iloc[0]["realized_pnl"], 0.0)
        self.assertEqual(account.iloc[0]["closing_unrealized_pnl"], 200.0)
        self.assertFalse(
            any(
                fragment in column
                for column in account.columns
                for fragment in forbidden_public_fragments
            )
        )
        input_manifest = json.loads(
            (output / "input_manifest.json").read_text(encoding="utf-8")
        )
        input_paths = {item["path"] for item in input_manifest["files"]}
        self.assertIn(
            str(
                (
                    self.config.level2.root
                    / date
                    / "000001.SZ"
                    / "events.parquet"
                ).resolve()
            ),
            input_paths,
        )
        retry_status, retry_output = publish_accounting_result(result, self.config)
        self.assertEqual(retry_status, "no_op_same_inputs")
        self.assertEqual(retry_output, output)

    def test_bootstrap_without_window_trades_uses_audited_reference_fallback(self) -> None:
        date = "20260810"
        self._write_target(date, {"000001.SZ": (100, 150000)})
        self._write_level2(date, {"000001.SZ": []})

        result = run_accounting(self.config, date)

        fill = result.fills.iloc[0]
        self.assertEqual(fill["price_source"], "target_reference_price")
        self.assertEqual(fill["fill_price"], 15.0)
        self.assertEqual(result.summary["performance"]["net_pnl"], 0.0)
        self.assertTrue(result.summary["warnings"])

    def test_intraday_uses_target_differences_without_order_files(self) -> None:
        previous = "20260810"
        current = "20260811"
        self._write_target(previous, {"000001.SZ": (100, 100000)})
        self._write_level2(
            previous,
            {"000001.SZ": [("09:31:00.000", 100000, 100)]},
        )
        previous_result = run_accounting(self.config, previous)
        publish_accounting_result(previous_result, self.config)

        definitions = {
            "0930": (
                {"000001.SZ": (100, 100000), "000002.SZ": (100, 200000)},
                {"000001.SZ": (100, 100), "000002.SZ": (100, 0)},
            ),
            "0936": (
                {"000002.SZ": (100, 200000)},
                {"000002.SZ": (100, 0)},
            ),
            "1035": (
                {"000002.SZ": (100, 200000)},
                {"000002.SZ": (100, 0)},
            ),
            "1310": (
                {"000002.SZ": (100, 200000)},
                {"000002.SZ": (100, 0)},
            ),
            "1405": (
                {"000002.SZ": (100, 200000)},
                {"000002.SZ": (100, 0)},
            ),
        }
        self._write_intraday_targets(current, definitions)
        self._write_level2(
            current,
            {
                "000001.SZ": [
                    ("09:40:00.000", 110000, 100),
                    ("14:59:00.000", 120000, 100),
                ],
                "000002.SZ": [
                    ("09:31:00.000", 200000, 100),
                    ("14:59:00.000", 210000, 100),
                ],
            },
        )

        intraday_config = replace(
            self.config,
            bootstrap_target_ms=_time_ms("11:30:00.000"),
        )
        result = run_accounting(intraday_config, current)

        self.assertEqual(result.mode, "intraday")
        self.assertEqual(
            [transition["window"] for transition in result.audit["transitions"]],
            [
                "0930_0936",
                "0936_1035",
                "1035_1130",
                "1310_1405",
                "1405_1455",
            ],
        )
        self.assertEqual(len(result.fills), 2)
        by_symbol = result.symbol_pnl.set_index("symbol")
        self.assertEqual(by_symbol.loc["000001.SZ", "net_pnl"], 100.0)
        self.assertEqual(by_symbol.loc["000002.SZ", "net_pnl"], 100.0)
        self.assertEqual(by_symbol.loc["000001.SZ", "realized_pnl"], 100.0)
        self.assertEqual(
            by_symbol.loc["000001.SZ", "closing_unrealized_pnl"], 0.0
        )
        self.assertEqual(by_symbol.loc["000002.SZ", "realized_pnl"], 0.0)
        self.assertEqual(
            by_symbol.loc["000002.SZ", "closing_unrealized_pnl"], 100.0
        )
        self.assertEqual(result.summary["performance"]["net_pnl"], 200.0)
        self.assertEqual(result.summary["performance"]["realized_pnl"], 100.0)
        self.assertEqual(result.summary["closing"]["unrealized_pnl"], 100.0)
        final = result.final_positions.iloc[0]
        self.assertEqual(final["symbol"], "000002.SZ")
        self.assertEqual(final["holding_number"], 100)
        self.assertEqual(final["sellable_number"], 0)
        self.assertEqual(final["locked_number"], 100)
        self.assertFalse((self.root / "rebalance_plan").exists())

    def test_t_plus_one_rejects_a_target_that_sells_bootstrap_buys(self) -> None:
        previous = "20260810"
        current = "20260811"
        self._write_target(previous, {"000001.SZ": (100, 100000)})
        self._write_level2(
            previous,
            {"000001.SZ": [("09:31:00.000", 100000, 100)]},
        )
        publish_accounting_result(
            run_accounting(self.config, previous), self.config
        )
        definitions = {
            "0930": (
                {"000001.SZ": (100, 100000), "000002.SZ": (100, 200000)},
                {"000001.SZ": (100, 100), "000002.SZ": (100, 0)},
            ),
            "0936": ({"000001.SZ": (100, 100000)}, {"000001.SZ": (100, 100)}),
            "1035": ({"000001.SZ": (100, 100000)}, {"000001.SZ": (100, 100)}),
            "1310": ({"000001.SZ": (100, 100000)}, {"000001.SZ": (100, 100)}),
            "1405": ({"000001.SZ": (100, 100000)}, {"000001.SZ": (100, 100)}),
        }
        self._write_intraday_targets(current, definitions)
        self._write_level2(
            current,
            {
                "000001.SZ": [("09:31:00.000", 100000, 100)],
                "000002.SZ": [
                    ("09:31:00.000", 200000, 100),
                    ("09:40:00.000", 200000, 100),
                ],
            },
        )

        with self.assertRaisesRegex(ValueError, "T\+1 locked shares"):
            run_accounting(self.config, current)

    def test_half_open_window_assigns_boundary_trade_to_next_stage(self) -> None:
        series = TradeSeries(
            event_time_ms=pd.Series(
                [_time_ms("10:34:59.999"), _time_ms("10:35:00.000")]
            ).to_numpy(dtype="int64"),
            event_sequence=pd.Series([1, 2]).to_numpy(dtype="int64"),
            price_p4=pd.Series([100000, 200000]).to_numpy(dtype="int64"),
            quantity=pd.Series([100, 100]).to_numpy(dtype="int64"),
            amount_p4=pd.Series([10000000, 20000000]).to_numpy(dtype="int64"),
        )

        first = series.window(_time_ms("09:36:00.000"), _time_ms("10:35:00.000"))
        second = series.window(_time_ms("10:35:00.000"), _time_ms("11:30:00.000"))

        self.assertEqual(first.market_quantity, 100)
        self.assertEqual(first.market_amount_p4, 10000000)
        self.assertEqual(second.market_quantity, 100)
        self.assertEqual(second.market_amount_p4, 20000000)

    def test_partial_intraday_target_chain_fails_before_level2_read(self) -> None:
        date = "20260811"
        path = self._write_target(
            date, {"000001.SZ": (100, 100000)}, window="0930_0936"
        )
        self._write_sellable(
            path, date, "0930", {"000001.SZ": (100, 100)}
        )

        with self.assertRaisesRegex(ValueError, "target chain is partial"):
            run_accounting(self.config, date)

    def test_missing_direct_events_file_is_rejected(self) -> None:
        date = "20260811"
        self._write_target(date, {"000001.SZ": (100, 100000)})
        (self.config.level2.root / date).mkdir()

        with self.assertRaisesRegex(
            FileNotFoundError, r"000001\.SZ/events\.parquet"
        ):
            run_accounting(self.config, date)

    def test_manifest_declared_missing_events_file_is_rejected(self) -> None:
        date = "20260811"
        self._write_target(date, {"000001.SZ": (100, 100000)})
        self._write_events_manifest(date, ["000001.SZ"])

        with self.assertRaisesRegex(
            FileNotFoundError, r"000001\.SZ/events\.parquet"
        ):
            run_accounting(self.config, date)

    def test_manifest_absent_suspended_position_is_carried_at_zero_return(
        self,
    ) -> None:
        previous = "20260810"
        current = "20260811"
        symbol = "000001.SZ"
        self._write_target(previous, {symbol: (100, 100000)})
        self._write_level2(
            previous,
            {symbol: [("09:31:00.000", 100000, 100)]},
        )
        publish_accounting_result(
            run_accounting(self.config, previous), self.config
        )

        held = ({symbol: (100, 125000)}, {symbol: (100, 100)})
        definitions = {
            "0930": held,
            "0936": held,
            "1035": held,
            "1310": held,
            "1405": ({}, {}),
        }
        self._write_intraday_targets(current, definitions)
        manifest_path = self._write_events_manifest(current, [])

        result = run_accounting(self.config, current)

        self.assertTrue(result.fills.empty)
        final = result.final_positions.iloc[0]
        self.assertEqual(final["symbol"], symbol)
        self.assertEqual(final["holding_number"], 100)
        self.assertEqual(final["sellable_number"], 100)
        self.assertEqual(final["close_price"], 10.0)
        self.assertEqual(final["close_price_source"], "suspended_zero_return")
        for stage in ("0930", "0936", "1035", "1310", "1405"):
            stage_name = next(
                name for name in result.stage_positions if f"_{stage}_" in name
            )
            stage_position = result.stage_positions[stage_name].iloc[0]
            self.assertEqual(stage_position["mark_price"], 10.0)
            self.assertEqual(
                stage_position["price_source"], "suspended_zero_return"
            )
        pnl = result.symbol_pnl.iloc[0]
        self.assertEqual(pnl["sell_number"], 0)
        self.assertEqual(pnl["net_pnl"], 0.0)
        self.assertEqual(pnl["realized_pnl"], 0.0)
        self.assertEqual(result.summary["performance"]["net_pnl"], 0.0)
        self.assertEqual(result.audit["run_status"], "ok_with_warnings")
        self.assertEqual(
            result.audit["level2"]["suspended_symbols"], [symbol]
        )
        self.assertEqual(
            result.audit["level2"]["events_manifest"], str(manifest_path)
        )
        self.assertEqual(
            result.audit["suspended_transitions"],
            [
                {
                    "stage": "1405",
                    "window": "1405_1455",
                    "symbol": symbol,
                    "before_holding_number": 100,
                    "requested_target_holding_number": 0,
                    "carried_holding_number": 100,
                    "skipped_trade_number": 100,
                    "action": "suspended_target_change_skipped",
                }
            ],
        )
        reconciliation = result.audit["reconciliation"]
        self.assertFalse(
            reconciliation["final_holdings_equal_last_theoretical_target"]
        )
        self.assertTrue(reconciliation["final_holdings_equal_effective_target"])
        self.assertIn(manifest_path, result.input_paths)

    def test_moving_average_partial_sale_rounds_and_full_sale_clears_basis(self) -> None:
        ledger = CostBasisLedger()

        buy = ledger.buy("000001.SZ", 3, 100, 2)
        first_sale = ledger.sell("000001.SZ", 1, 40, 1)
        final_sale = ledger.sell("000001.SZ", 2, 80, 1)

        self.assertEqual(buy.remaining.gross_basis_p4, 100)
        self.assertEqual(buy.remaining.net_basis_p4, 102)
        self.assertEqual(first_sale.gross_basis_released_p4, 33)
        self.assertEqual(first_sale.net_basis_released_p4, 34)
        self.assertEqual(first_sale.realized_gross_pnl_p4, 7)
        self.assertEqual(first_sale.realized_net_pnl_p4, 5)
        self.assertEqual(first_sale.remaining.gross_basis_p4, 67)
        self.assertEqual(first_sale.remaining.net_basis_p4, 68)
        self.assertEqual(final_sale.gross_basis_released_p4, 67)
        self.assertEqual(final_sale.net_basis_released_p4, 68)
        self.assertEqual(final_sale.remaining.quantity, 0)
        self.assertEqual(final_sale.remaining.gross_basis_p4, 0)
        self.assertEqual(final_sale.remaining.net_basis_p4, 0)
        self.assertEqual(ledger.states, {})

    def test_legacy_history_replay_supplies_next_day_cost_basis(self) -> None:
        previous = "20260810"
        current = "20260811"
        self._write_target(previous, {"000001.SZ": (100, 100000)})
        self._write_level2(
            previous,
            {"000001.SZ": [("09:31:00.000", 100000, 100)]},
        )
        previous_result = run_accounting(self.config, previous)
        _, previous_root = publish_accounting_result(previous_result, self.config)

        summary_path = previous_root / "daily_summary.json"
        summary = json.loads(summary_path.read_text(encoding="utf-8"))
        summary["schema_version"] = 1
        summary_path.write_text(json.dumps(summary), encoding="utf-8")
        final_path = previous_root / "final_positions.csv"
        final = pd.read_csv(final_path)
        final = final.drop(
            columns=[
                "cost_basis",
                "cost_basis_p4",
                "average_cost",
                "unrealized_pnl",
                "unrealized_pnl_p4",
                "unrealized_return_on_cost",
            ]
        )
        final.to_csv(final_path, index=False)

        history = replay_cost_basis_history(self.config.data_root, previous)
        self.assertEqual(history.states["000001.SZ"].gross_basis_p4, 10000000)
        definitions = {
            stage: ({}, {})
            for stage in ("0930", "0936", "1035", "1310", "1405")
        }
        self._write_intraday_targets(current, definitions)
        self._write_level2(
            current,
            {"000001.SZ": [("09:31:00.000", 110000, 100)]},
        )

        result = run_accounting(self.config, current)

        self.assertEqual(result.audit["cost_basis"]["source"], "legacy_history_replay")
        self.assertEqual(result.summary["performance"]["realized_pnl"], 100.0)
        self.assertEqual(result.summary["closing"]["unrealized_pnl"], 0.0)
        self.assertEqual(result.summary["performance"]["net_pnl"], 100.0)
        _, current_root = publish_accounting_result(result, self.config)
        account = pd.read_csv(self.config.data_root / "daily_account.csv")
        self.assertEqual(len(account), 2)
        self.assertEqual(account.iloc[1]["realized_pnl"], 100.0)
        self.assertEqual(account.iloc[1]["closing_unrealized_pnl"], 0.0)
        manifest = json.loads(
            (current_root / "input_manifest.json").read_text(encoding="utf-8")
        )
        manifest_paths = {item["path"] for item in manifest["files"]}
        self.assertIn(str((previous_root / "estimated_fills.csv").resolve()), manifest_paths)

    def test_buy_cost_is_capitalized_and_sell_cost_is_realized(self) -> None:
        previous = "20260810"
        current = "20260811"
        fee_config = replace(
            self.config,
            costs=CostConfig(
                commission_rate=Decimal("0.001"),
                minimum_commission_p4=0,
                sell_stamp_duty_rate=Decimal("0.002"),
                transfer_fee_rate=Decimal("0.0001"),
            ),
        )
        self._write_target(previous, {"000001.SZ": (100, 100000)})
        self._write_level2(
            previous,
            {
                "000001.SZ": [
                    ("09:31:00.000", 100000, 100),
                    ("14:59:00.000", 120000, 100),
                ]
            },
        )
        previous_result = run_accounting(fee_config, previous)
        publish_accounting_result(previous_result, fee_config)

        self.assertEqual(previous_result.summary["trading"]["buy_cost"], 1.1)
        self.assertEqual(previous_result.summary["performance"]["gross_pnl"], 200.0)
        self.assertEqual(previous_result.summary["performance"]["net_pnl"], 198.9)
        self.assertEqual(
            previous_result.summary["closing"]["unrealized_pnl"], 198.9
        )

        definitions = {
            stage: ({}, {})
            for stage in ("0930", "0936", "1035", "1310", "1405")
        }
        self._write_intraday_targets(current, definitions)
        self._write_level2(
            current,
            {"000001.SZ": [("09:31:00.000", 110000, 100)]},
        )

        result = run_accounting(fee_config, current)

        self.assertEqual(result.summary["trading"]["sell_cost"], 3.41)
        self.assertEqual(result.summary["performance"]["realized_pnl"], 95.49)
        self.assertEqual(result.summary["performance"]["gross_pnl"], -100.0)
        self.assertEqual(result.summary["performance"]["net_pnl"], -103.41)
        self.assertEqual(result.summary["performance"]["cumulative_pnl"], 95.49)
        self.assertEqual(result.summary["closing"]["unrealized_pnl"], 0.0)
        internal_carry = result.cost_basis_state["carry"]
        self.assertEqual(
            internal_carry["cumulative_realized_gross_pnl_p4"], 1000000
        )
        self.assertEqual(
            internal_carry["cumulative_realized_net_pnl_p4"], 954900
        )

    def test_existing_legacy_schema_output_is_not_silently_reused(self) -> None:
        date = "20260810"
        self._write_target(date, {"000001.SZ": (100, 100000)})
        self._write_level2(
            date,
            {"000001.SZ": [("09:31:00.000", 100000, 100)]},
        )
        result = run_accounting(self.config, date)
        _, output = publish_accounting_result(result, self.config)
        audit_path = output / "audit.json"
        audit = json.loads(audit_path.read_text(encoding="utf-8"))
        audit["schema_version"] = 1
        audit_path.write_text(json.dumps(audit), encoding="utf-8")

        with self.assertRaisesRegex(FileExistsError, "older accounting schema"):
            publish_accounting_result(result, self.config)

    def test_previous_state_must_match_reported_fee_inclusive_basis(self) -> None:
        date = "20260810"
        self._write_target(date, {"000001.SZ": (100, 100000)})
        self._write_level2(
            date,
            {"000001.SZ": [("09:31:00.000", 100000, 100)]},
        )
        _, output = publish_accounting_result(
            run_accounting(self.config, date), self.config
        )
        state_path = output / "cost_basis_state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        state["positions"][0]["net_basis_p4"] += 1
        state_path.write_text(json.dumps(state), encoding="utf-8")

        with self.assertRaisesRegex(
            ValueError, "reported cost basis does not match internal net basis"
        ):
            load_previous_cost_basis(self.config.data_root, date)


if __name__ == "__main__":
    unittest.main()
