from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import pandas as pd

from get_position.configuration import DEFAULT_CONFIG_PATH, load_config
from get_position.price_providers import (
    MdlBackupPriceProvider,
    PriceLoadResult,
    RealtimePriceProviderPlaceholder,
    ReferenceClosePriceProvider,
    apply_reference_fallback,
)
from get_position.run_intraday_rebalance import _intraday_config


SHANGHAI_CONFIG = {
    "filename": "mdl_4_4_0.csv",
    "security_column": "SecurityID",
    "price_column": "LastPrice",
    "time_column": "UpdateTime",
    "sequence_column": "SeqNo",
    "filters": {},
    "tradability": {
        "status_column": "InstruStatus",
        "local_time_column": "LocalTime",
        "static_limits": {
            "filename": "mdl_4_23_0.csv",
            "encoding": "gb18030",
            "security_column": "SecurityID",
            "time_column": "UpdateTime",
            "sequence_column": "SeqNo",
            "high_limit_column": "HighLimitPrice",
            "low_limit_column": "LowLimitPrice",
            "filters": {
                "MarketClass": ["ASHR"],
                "AssetClass": ["ES"],
                "SubAssetClass": ["ASH", "KSH"],
            },
        },
    },
}
SHENZHEN_CONFIG = {
    "filename": "mdl_6_28_0.csv",
    "security_column": "SecurityID",
    "price_column": "LastPrice",
    "time_column": "UpdateTime",
    "sequence_column": "SeqNo",
    "filters": {"MDStreamID": "010", "SecurityIDSource": "102"},
    "tradability": {
        "status_column": "TradingPhaseCode",
        "local_time_column": "LocalTime",
        "high_limit_column": "HighLimitPrice",
        "low_limit_column": "LowLimitPrice",
    },
}

TRADABILITY_CONFIG = {
    "enabled": True,
    "max_observation_age_seconds": 300,
    "missing_data_policy": "skip_constraint",
    "halt_policy": "freeze_both_sides",
    "limit_up_policy": "freeze_both_sides",
    "limit_down_policy": "block_buy_allow_normal_sell",
}


class ConfigurationTest(unittest.TestCase):
    def test_default_config_declares_required_limits_and_price_modes(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)

        self.assertEqual(config["portfolio"]["invest_ratio"], 0.7)
        self.assertEqual(config["portfolio"]["account_nominal_value_peak"], 10000000)
        self.assertEqual(config["portfolio"]["timing_exposure_scale"], 0.7)
        self.assertEqual(config["portfolio"]["max_security_weight"], 0.005)
        self.assertEqual(config["portfolio"]["max_industry_weight"], 0.1)
        self.assertEqual(
            config["output"]["filename_template"],
            "zzq_portfolio_{signal_date}.csv",
        )
        self.assertEqual(config["price"]["mode"], "reference_close")
        self.assertEqual(config["intraday"]["max_stage_turnover_rate"], 0.02)
        self.assertEqual(
            config["intraday"]["target_value_tolerance_peak_rate"], 0.005
        )
        self.assertEqual(
            config["intraday"]["opening_restore_max_buy_peak_rate"], 0.04
        )
        self.assertEqual(config["intraday"]["excluded_bottom_count"], 2000)
        self.assertEqual(
            config["intraday"][
                "morning_phase1_exposure_change_fraction"
            ],
            0.6,
        )
        self.assertEqual(
            config["intraday"][
                "afternoon_phase1_exposure_change_fraction"
            ],
            0.5,
        )
        self.assertNotIn(
            "phase1_turnover_fraction",
            config["intraday"],
        )
        self.assertNotIn(
            "afternoon_phase1_turnover_fraction", config["intraday"]
        )
        self.assertEqual(
            config["intraday"]["stage_filename_template"],
            "zzq_portfolio_{trade_date}_{window}.csv",
        )
        self.assertEqual(config["intraday"]["price_mode"], "current")
        self.assertEqual(
            config["intraday"]["price_cutoffs"],
            {
                "0930": "09:30:00.000",
                "0936": "09:36:00.000",
                "1310": "13:09:10.000",
            },
        )
        self.assertEqual(
            config["intraday"]["price_time_slices"],
            {
                "1310": {
                    "lookback_seconds": 60,
                    "expanded_lookback_seconds": 300,
                    "ordering_grace_milliseconds": 5000,
                }
            },
        )
        self.assertEqual(
            config["trading_units"]["star_market_minimum_shares"], 200
        )
        self.assertEqual(config["price"]["current"]["provider"], "mdl_backup")
        self.assertEqual(
            config["price"]["current"]["backup_root"],
            "/home/sunc/L2Flow/MDL/msg_backup",
        )
        self.assertEqual(config["intraday"]["tradability"], TRADABILITY_CONFIG)
        self.assertEqual(
            config["price"]["current"]["shanghai"]["tradability"]
            ["status_column"],
            "InstruStatus",
        )
        self.assertEqual(
            config["price"]["current"]["shenzhen"]["tradability"]
            ["status_column"],
            "TradingPhaseCode",
        )

    def test_invalid_price_mode_is_rejected(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)
        config["price"]["mode"] = "silent_guess"
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "price.mode"):
                load_config(path)

    def test_invalid_opening_restore_buy_cap_is_rejected(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)
        config["intraday"]["opening_restore_max_buy_peak_rate"] = 0
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "opening_restore_max_buy_peak_rate"
            ):
                _intraday_config(load_config(path))

    def test_invalid_afternoon_exposure_change_fraction_is_rejected(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)
        config["intraday"][
            "afternoon_phase1_exposure_change_fraction"
        ] = 1.01
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "afternoon_phase1_exposure_change_fraction"
            ):
                _intraday_config(load_config(path))

    def test_invalid_target_value_tolerance_is_rejected(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)
        config["intraday"]["target_value_tolerance_peak_rate"] = 1.01
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.json"
            path.write_text(json.dumps(config), encoding="utf-8")
            with self.assertRaisesRegex(
                ValueError, "target_value_tolerance_peak_rate"
            ):
                _intraday_config(load_config(path))

    def test_invalid_price_time_slices_are_rejected(self) -> None:
        cases = (
            ("lookback_seconds", 0, "lookback_seconds must be positive"),
            (
                "expanded_lookback_seconds",
                59,
                "must be at least lookback_seconds",
            ),
            (
                "ordering_grace_milliseconds",
                -1,
                "must be in \\[0, 60000\\]",
            ),
            (
                "ordering_grace_milliseconds",
                60001,
                "must be in \\[0, 60000\\]",
            ),
        )
        for key, value, message in cases:
            with self.subTest(key=key, value=value):
                config = load_config(DEFAULT_CONFIG_PATH)
                config["intraday"]["price_time_slices"]["1310"][key] = value
                with self.assertRaisesRegex(ValueError, message):
                    _intraday_config(config)

    def test_price_time_slice_stage_requires_a_cutoff(self) -> None:
        config = load_config(DEFAULT_CONFIG_PATH)
        config["intraday"]["price_time_slices"]["unexpected"] = dict(
            config["intraday"]["price_time_slices"]["1310"]
        )

        with self.assertRaisesRegex(ValueError, "stages without price cutoffs"):
            _intraday_config(config)


class PriceProviderTest(unittest.TestCase):
    def test_reference_close_provider(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "tonglian.parquet"
            pd.DataFrame(
                {
                    "wind_code": ["600000.SH", "000001.SZ"],
                    "mkt_equd.CLOSE_PRICE": [9.21, 11.19],
                }
            ).to_parquet(path, index=False)

            result = ReferenceClosePriceProvider(
                path, "mkt_equd.CLOSE_PRICE"
            ).load_prices(
                ["000001.SZ", "600000.SH"], pd.Timestamp("2026-08-07")
            )

        prices = result.prices.set_index("symbol")["price"].to_dict()
        self.assertEqual(prices, {"600000.SH": 9.21, "000001.SZ": 11.19})
        self.assertEqual(result.metadata["provider"], "reference_close")

    def test_mdl_backup_provider_keeps_latest_exchange_snapshots(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "mdl_4_4_0.csv").write_text(
                "SecurityID,LastPrice,UpdateTime,SeqNo\n"
                "600000,9.10,09:30:00.000,1\n"
                "600001,8.00,09:30:00.000,2\n"
                "600000,9.25,10:00:00.000,3\n",
                encoding="utf-8",
            )
            # Real 6.28 backups have one trailing empty field beyond the header.
            (day_root / "mdl_6_28_0.csv").write_text(
                "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,"
                "LastPrice,SeqNo\n"
                "09:30:00.000,010,000001,102 ,11.10,1,\n"
                "09:31:00.000,900,000001,102 ,99.99,2,\n"
                "10:00:00.000,010,000001,102 ,11.35,3,\n",
                encoding="utf-8",
            )
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                chunk_rows=2,
            )

            result = provider.load_prices(
                ["600000.SH", "000001.SZ"], pd.Timestamp("2026-08-10")
            )

        prices = result.prices.set_index("symbol")["price"].to_dict()
        self.assertEqual(prices, {"600000.SH": 9.25, "000001.SZ": 11.35})
        self.assertEqual(result.metadata["provider"], "mdl_backup")
        self.assertEqual(result.metadata["sources"]["4.4"]["rows_read"], 3)
        self.assertEqual(result.metadata["sources"]["6.28"]["matched_rows"], 2)

    def test_mdl_backup_provider_enforces_business_time_cutoff(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "mdl_4_4_0.csv").write_text(
                "SecurityID,LastPrice,UpdateTime,SeqNo\n"
                "600000,9.10,09:35:59.999,1\n"
                "600000,9.25,09:36:00.001,2\n",
                encoding="utf-8",
            )
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                chunk_rows=2,
                business_time_cutoff="09:36:00.000",
            )

            result = provider.load_prices(
                ["600000.SH"], pd.Timestamp("2026-08-10")
            )

        self.assertEqual(result.prices.iloc[0]["price"], 9.10)
        self.assertEqual(
            result.metadata["sources"]["4.4"]["requested_rows_after_cutoff"], 1
        )

    def test_mdl_provider_derives_limit_and_halt_direction_permissions(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "mdl_4_4_0.csv").write_text(
                "UpdateTime,SecurityID,LastPrice,InstruStatus,LocalTime,SeqNo\n"
                "09:35:59.000,600000,10.08,TRADE,09:35:59.100,1\n"
                "09:35:59.000,600001,8.00,SUSP,09:35:59.100,2\n",
                encoding="utf-8",
            )
            (day_root / "mdl_4_23_0.csv").write_text(
                "SecurityID,UpdateTime,MarketClass,AssetClass,SubAssetClass,"
                "HighLimitPrice,LowLimitPrice,LocalTime,SeqNo\n"
                "600000,08:00:00.000,ASHR,ES,ASH,10.08,8.24,08:00:00.100,1\n"
                "600001,08:00:00.000,ASHR,ES,ASH,8.80,7.20,08:00:00.100,2\n",
                encoding="gb18030",
            )
            (day_root / "mdl_6_28_0.csv").write_text(
                "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,"
                "TradingPhaseCode,LastPrice,HighLimitPrice,LowLimitPrice,"
                "LocalTime,SeqNo\n"
                "09:35:59.000,010,000001,102,T0,9.00,11.00,9.00,"
                "09:35:59.100,1\n",
                encoding="utf-8",
            )
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                chunk_rows=2,
                business_time_cutoff="09:36:00.000",
                tradability=TRADABILITY_CONFIG,
            )

            result = provider.load_prices(
                ["600000.SH", "600001.SH", "000001.SZ"],
                pd.Timestamp("2026-08-10"),
            )

        status = result.tradability.set_index("symbol")
        self.assertEqual(status.loc["600000.SH", "tradability_state"], "LIMIT_UP")
        self.assertFalse(bool(status.loc["600000.SH", "buy_allowed"]))
        self.assertFalse(bool(status.loc["600000.SH", "sell_allowed"]))
        self.assertEqual(status.loc["600001.SH", "tradability_state"], "HALTED")
        self.assertFalse(bool(status.loc["600001.SH", "buy_allowed"]))
        self.assertFalse(bool(status.loc["600001.SH", "sell_allowed"]))
        self.assertEqual(status.loc["000001.SZ", "tradability_state"], "LIMIT_DOWN")
        self.assertFalse(bool(status.loc["000001.SZ", "buy_allowed"]))
        self.assertTrue(bool(status.loc["000001.SZ", "sell_allowed"]))

    def test_stale_tradability_observation_skips_constraints(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "mdl_4_4_0.csv").write_text(
                "UpdateTime,SecurityID,LastPrice,InstruStatus,LocalTime,SeqNo\n"
                "09:30:59.000,600000,10.08,SUSP,09:30:59.100,1\n",
                encoding="utf-8",
            )
            (day_root / "mdl_4_23_0.csv").write_text(
                "SecurityID,UpdateTime,MarketClass,AssetClass,SubAssetClass,"
                "HighLimitPrice,LowLimitPrice,LocalTime,SeqNo\n"
                "600000,08:00:00.000,ASHR,ES,ASH,10.08,8.24,08:00:00.100,1\n",
                encoding="gb18030",
            )
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="09:36:00.000",
                tradability=TRADABILITY_CONFIG,
            )

            result = provider.load_prices(
                ["600000.SH"], pd.Timestamp("2026-08-10")
            )

        row = result.tradability.iloc[0]
        self.assertEqual(row["status_quality"], "STALE")
        self.assertEqual(row["tradability_state"], "UNKNOWN")
        self.assertTrue(bool(row["buy_allowed"]))
        self.assertTrue(bool(row["sell_allowed"]))
        self.assertTrue(
            any(
                "tradability_data_partial" in warning
                for warning in result.metadata["tradability"]["warnings"]
            )
        )

    def test_required_current_price_file_still_fails_when_tradability_is_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "20260810").mkdir()
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="09:36:00.000",
                tradability=TRADABILITY_CONFIG,
            )

            with self.assertRaisesRegex(
                FileNotFoundError, "MDL snapshot file does not exist"
            ):
                provider.load_prices(
                    ["600000.SH"], pd.Timestamp("2026-08-10")
                )

    def test_optional_state_load_fails_open_per_missing_market(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            (Path(directory) / "20260810").mkdir()
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="09:36:00.000",
                tradability=TRADABILITY_CONFIG,
                strict_dynamic_files=False,
            )

            result = provider.load_prices(
                ["600000.SH", "000001.SZ"], pd.Timestamp("2026-08-10")
            )

        status = result.tradability.set_index("symbol")
        self.assertEqual(set(status["tradability_state"]), {"UNKNOWN"})
        self.assertTrue(status["buy_allowed"].all())
        self.assertTrue(status["sell_allowed"].all())
        self.assertEqual(result.metadata["sources"]["4.4"]["status"], "unavailable")
        self.assertEqual(result.metadata["sources"]["6.28"]["status"], "unavailable")

    def test_mdl_sliced_provider_uses_strict_window_and_expands_missing(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260814"
            day_root.mkdir()
            shanghai_path = day_root / "mdl_4_4_0.csv"
            shanghai_path.write_text(
                "UpdateTime,SecurityID,LastPrice,SeqNo\n"
                "13:04:09.999,600002,8.00,1\n"
                "13:07:00.000,600001,8.10,2\n"
                "13:09:09.000,600000,9.10,1\n"
                "13:09:09.000,600000,9.20,2\n"
                "13:09:09.000,600000,9.22,2\n"
                "13:09:10.000,600000,99.00,99\n"
                "13:09:11.000,600000,100.00,100\n"
                "13:09:15.000,600000,101.00,101\n",
                encoding="utf-8",
            )
            shenzhen_path = day_root / "mdl_6_28_0.csv"
            shenzhen_path.write_text(
                "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,LastPrice,SeqNo\n"
                "13:08:20.000,010,000001,102,11.10,1\n"
                "13:08:30.000,900,000001,102,99.00,2\n"
                "13:08:40.000,010,000001,999,98.00,3\n"
                "13:09:10.000,010,000001,102,97.00,4\n"
                "13:09:15.000,010,000001,102,96.00,5\n",
                encoding="utf-8",
            )
            shanghai_size = shanghai_path.stat().st_size
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="13:09:10.000",
                time_slice={
                    "lookback_seconds": 60,
                    "expanded_lookback_seconds": 300,
                    "ordering_grace_milliseconds": 5000,
                },
            )

            result = provider.load_prices(
                ["600000.SH", "600001.SH", "600002.SH", "000001.SZ"],
                pd.Timestamp("2026-08-14"),
            )

        prices = result.prices.set_index("symbol")
        self.assertEqual(
            set(prices.index), {"600000.SH", "600001.SH", "000001.SZ"}
        )
        self.assertEqual(prices.loc["600000.SH", "price"], 9.22)
        self.assertEqual(
            prices.loc["600000.SH", "price_timestamp"],
            "20260814 13:09:09.000",
        )
        self.assertEqual(prices.loc["600001.SH", "price"], 8.10)
        self.assertEqual(prices.loc["000001.SZ", "price"], 11.10)
        self.assertEqual(result.metadata["read_strategy"], "byte_time_slice")
        self.assertEqual(result.metadata["missing_symbols"], 1)
        self.assertEqual(result.metadata["missing_symbol_sample"], ["600002.SH"])

        shanghai = result.metadata["sources"]["4.4"]
        self.assertEqual(shanghai["window_start"], "13:08:10.000")
        self.assertEqual(shanghai["window_end"], "13:09:10.000")
        self.assertEqual(shanghai["expanded_window_start"], "13:04:10.000")
        self.assertEqual(shanghai["recent_window_missing_symbols"], 2)
        self.assertEqual(shanghai["expanded_window_recovered_symbols"], 1)
        self.assertEqual(shanghai["missing_after_expansion_symbols"], 1)
        self.assertEqual(shanghai["missing_symbol_sample"], ["600002"])
        self.assertEqual(shanghai["snapshot_size"], shanghai_size)
        self.assertGreater(shanghai["bytes_scanned"], 0)
        self.assertGreater(shanghai["rows_scanned"], 0)
        self.assertGreaterEqual(
            shanghai["scan_end_offset"], shanghai["scan_start_offset"]
        )
        self.assertGreaterEqual(shanghai["elapsed_seconds"], 0)
        self.assertEqual(shanghai["out_of_order_rows"], 0)
        self.assertIn("expanded", shanghai["phases"])

        shenzhen = result.metadata["sources"]["6.28"]
        self.assertEqual(shenzhen["matched_rows"], 1)
        self.assertEqual(shenzhen["recent_window_missing_symbols"], 0)
        self.assertNotIn("expanded", shenzhen["phases"])

    def test_mdl_sliced_provider_requires_time_as_first_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260814"
            day_root.mkdir()
            (day_root / "mdl_4_4_0.csv").write_text(
                "SecurityID,LastPrice,UpdateTime,SeqNo\n"
                "600000,9.10,13:09:09.000,1\n",
                encoding="utf-8",
            )
            provider = MdlBackupPriceProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="13:09:10.000",
                time_slice={
                    "lookback_seconds": 60,
                    "expanded_lookback_seconds": 300,
                    "ordering_grace_milliseconds": 5000,
                },
            )

            with self.assertRaisesRegex(ValueError, "time column must be first"):
                provider.load_prices(
                    ["600000.SH"], pd.Timestamp("2026-08-14")
                )

    def test_mdl_sliced_provider_does_not_read_past_initial_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260814"
            day_root.mkdir()
            path = day_root / "mdl_4_4_0.csv"
            path.write_text(
                "UpdateTime,SecurityID,LastPrice,SeqNo\n"
                "13:08:20.000,600000,9.10,1\n"
                "13:09:15.000,600000,9.20,2\n",
                encoding="utf-8",
            )

            class GrowingFileProvider(MdlBackupPriceProvider):
                appended = False

                def _scan_slice_phase(self, **kwargs):
                    result = super()._scan_slice_phase(**kwargs)
                    if not self.appended:
                        with kwargs["path"].open("a", encoding="utf-8") as handle:
                            handle.write("13:07:00.000,600001,8.10,3\n")
                        self.appended = True
                    return result

            provider = GrowingFileProvider(
                backup_root=Path(directory),
                shanghai=SHANGHAI_CONFIG,
                shenzhen=SHENZHEN_CONFIG,
                business_time_cutoff="13:09:10.000",
                time_slice={
                    "lookback_seconds": 60,
                    "expanded_lookback_seconds": 300,
                    "ordering_grace_milliseconds": 5000,
                },
            )

            result = provider.load_prices(
                ["600001.SH"], pd.Timestamp("2026-08-14")
            )

        self.assertEqual(len(result.prices), 0)
        self.assertEqual(result.metadata["missing_symbols"], 1)
        source = result.metadata["sources"]["4.4"]
        self.assertTrue(source["source_grew_during_read"])
        self.assertGreater(
            source["source_after_read"]["size"], source["snapshot_size"]
        )
        self.assertEqual(source["missing_after_expansion_symbols"], 1)

    def test_reference_fallback_replaces_missing_or_zero_current_price(self) -> None:
        current = PriceLoadResult(
            prices=pd.DataFrame(
                {
                    "symbol": ["600000.SH", "000001.SZ"],
                    "price": [0.0, 11.35],
                    "price_timestamp": ["20260810 09:25", "20260810 10:00"],
                    "price_source": ["mdl", "mdl"],
                }
            ),
            metadata={"provider": "mdl_backup"},
        )
        reference = PriceLoadResult(
            prices=pd.DataFrame(
                {
                    "symbol": ["600000.SH", "000001.SZ"],
                    "price": [9.21, 11.19],
                    "price_timestamp": ["20260807", "20260807"],
                    "price_source": ["reference", "reference"],
                }
            ),
            metadata={"provider": "reference_close"},
        )

        result = apply_reference_fallback(current, reference, enabled=True)

        selected = result.prices.set_index("symbol")
        self.assertEqual(selected.loc["600000.SH", "price"], 9.21)
        self.assertEqual(selected.loc["600000.SH", "price_source"], "reference")
        self.assertEqual(selected.loc["000001.SZ", "price"], 11.35)
        self.assertEqual(selected.loc["000001.SZ", "price_source"], "mdl")
        self.assertEqual(result.metadata["reference_fallback_symbols"], 1)

    def test_realtime_provider_is_an_explicit_placeholder(self) -> None:
        with self.assertRaisesRegex(NotImplementedError, "not connected"):
            RealtimePriceProviderPlaceholder().load_prices(
                ["000001.SZ"], pd.Timestamp("2026-08-10")
            )


if __name__ == "__main__":
    unittest.main()
