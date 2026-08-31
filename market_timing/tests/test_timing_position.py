from __future__ import annotations

import argparse
import csv
import io
import json
import tempfile
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pandas as pd

from get_position.timing_provider import load_committed_timing_signal
from market_timing.mdl_minute_sampler import (
    MdlExchangeSpec,
    MinuteWindow,
    sample_mdl_minute,
)
from market_timing.run_timing_position import (
    STAGE_WINDOWS,
    _discover_signal,
    _previous_afternoon_code,
    _wait_until_window_ready,
    run,
)
from market_timing.run_manual_timing_position import run as run_manual
from market_timing.timing_position import (
    AFTERNOON_STAGE,
    MDL_PREVIOUS_CLOSE_REQUIRED,
    MORNING_STAGE,
    NO_SIGNAL,
    REFERENCE_SIGNAL_CLOSE_REQUIRED,
    QuoteObservation,
    SecurityReference,
    calculate_afternoon_position,
    calculate_mean_return,
    calculate_morning_position,
    classify_return,
    load_reference_universe,
    load_timing_config,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
MODULE_ROOT = REPO_ROOT / "market_timing"


class TimingPositionTest(unittest.TestCase):
    @staticmethod
    def _fixed_timing_config():
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ti_config"
            path.write_text(
                "00 -0.091489 0.42\n"
                "01 -0.041374 0.55\n"
                "10 -0.031808 0.30\n"
                "11 -0.027630 0.45\n"
                "0.8\n",
                encoding="utf-8",
            )
            return load_timing_config(path)

    def test_morning_discovers_second_previous_session_close_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = root / "2026-08-13_signal_close_t5_remove_tui.csv"
            expected.write_text(
                ",total rank,是否退市,close_price\n000001,1.0,False,10.0\n",
                encoding="utf-8",
            )
            with mock.patch(
                "market_timing.run_timing_position.MODULE_ROOT", root
            ):
                path, signal_date, reference_type = _discover_signal(
                    explicit=None,
                    stage=MORNING_STAGE,
                    trade_date=pd.Timestamp("2026-08-17"),
                )

        self.assertEqual(path, expected)
        self.assertEqual(signal_date, pd.Timestamp("2026-08-13"))
        self.assertEqual(reference_type, "second_prior_session_close")

    def test_morning_rejects_previous_session_close_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            wrong = Path(directory) / "2026-08-14_signal_close_t5_remove_tui.csv"
            wrong.write_text(
                ",total rank,是否退市,close_price\n000001,1.0,False,10.0\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ValueError, "2026-08-13_signal_close_t5_remove_tui.csv"
            ):
                _discover_signal(
                    explicit=wrong,
                    stage=MORNING_STAGE,
                    trade_date=pd.Timestamp("2026-08-17"),
                )

    def test_afternoon_discovers_previous_session_type0_noon_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            expected = (
                root / "2026-08-10_signal_noon_type0_basic_risk_control.csv"
            )
            expected.write_text(
                ",total rank,close_price\n000001,1.0,10.0\n",
                encoding="utf-8",
            )
            with mock.patch(
                "market_timing.run_timing_position.MODULE_ROOT", root
            ):
                path, signal_date, reference_type = _discover_signal(
                    explicit=None,
                    stage=AFTERNOON_STAGE,
                    trade_date=pd.Timestamp("2026-08-11"),
                )

        self.assertEqual(path, expected)
        self.assertEqual(signal_date, pd.Timestamp("2026-08-10"))
        self.assertEqual(reference_type, "prior_session_noon_close")

    def test_stage_windows_are_fixed_and_span_one_minute(self) -> None:
        self.assertEqual(
            (STAGE_WINDOWS[MORNING_STAGE].start, STAGE_WINDOWS[MORNING_STAGE].end),
            ("09:34:30.000", "09:35:30.000"),
        )
        self.assertEqual(
            (
                STAGE_WINDOWS[AFTERNOON_STAGE].start,
                STAGE_WINDOWS[AFTERNOON_STAGE].end,
            ),
            ("13:08:13.000", "13:09:13.000"),
        )

    def test_early_process_waits_until_window_end_plus_flush_delay(self) -> None:
        now = datetime(2026, 8, 11, 9, 34, 30, tzinfo=ZoneInfo("Asia/Shanghai"))
        with mock.patch("market_timing.run_timing_position.time.sleep") as sleeper:
            waited = _wait_until_window_ready(
                trade_date=pd.Timestamp("2026-08-11"),
                window=STAGE_WINDOWS[MORNING_STAGE],
                allow_wait=True,
                flush_delay_seconds=6,
                now=now,
            )
        self.assertEqual(waited, 66.0)
        sleeper.assert_called_once_with(66.0)

    def test_early_process_without_wait_flag_is_rejected(self) -> None:
        now = datetime(2026, 8, 11, 13, 9, 13, tzinfo=ZoneInfo("Asia/Shanghai"))
        with self.assertRaises(RuntimeError):
            _wait_until_window_ready(
                trade_date=pd.Timestamp("2026-08-11"),
                window=STAGE_WINDOWS[AFTERNOON_STAGE],
                allow_wait=False,
                flush_delay_seconds=6,
                now=now,
            )

    def test_late_process_uses_fixed_historical_window_without_waiting(self) -> None:
        now = datetime(2026, 8, 11, 15, 0, tzinfo=ZoneInfo("Asia/Shanghai"))
        with mock.patch("market_timing.run_timing_position.time.sleep") as sleeper:
            waited = _wait_until_window_ready(
                trade_date=pd.Timestamp("2026-08-11"),
                window=STAGE_WINDOWS[AFTERNOON_STAGE],
                allow_wait=False,
                flush_delay_seconds=6,
                now=now,
            )
        self.assertEqual(waited, 0.0)
        sleeper.assert_not_called()

    def test_threshold_boundaries_and_positions(self) -> None:
        config = self._fixed_timing_config()

        below = classify_return(config, MORNING_STAGE, Decimal("-0.091490"))
        at_low = classify_return(config, MORNING_STAGE, Decimal("-0.091489"))
        at_high = classify_return(config, MORNING_STAGE, Decimal("-0.041374"))
        afternoon_low = classify_return(
            config, AFTERNOON_STAGE, Decimal("-0.031808")
        )
        afternoon_high = classify_return(
            config, AFTERNOON_STAGE, Decimal("-0.027630")
        )

        self.assertEqual((below.code, below.component), (NO_SIGNAL, Decimal(0)))
        self.assertEqual((at_low.code, at_low.component), ("00", Decimal("0.42")))
        self.assertEqual((at_high.code, at_high.component), ("01", Decimal("0.55")))
        self.assertEqual(
            (afternoon_low.code, afternoon_low.component),
            ("10", Decimal("0.30")),
        )
        self.assertEqual(
            (afternoon_high.code, afternoon_high.component),
            ("11", Decimal("0.45")),
        )

        morning = calculate_morning_position(config, at_high, "10")
        afternoon = calculate_afternoon_position(config, afternoon_high, "01")
        self.assertEqual(morning.target_position, Decimal("0.85"))
        self.assertEqual(morning.combined_state, "10+01")
        self.assertEqual(afternoon.raw_position, Decimal("1.00"))
        self.assertEqual(afternoon.target_position, Decimal("0.800"))
        self.assertEqual(afternoon.carry_forward_component, Decimal("0.45"))

    def test_config_accepts_unordered_and_equal_thresholds(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ti_config"
            path.write_text(
                "00 -0.04 0.42\n"
                "01 -0.09 0.55\n"
                "10 0.02 0.30\n"
                "11 0.02 0.45\n"
                "0.8\n",
                encoding="utf-8",
            )
            config = load_timing_config(path)

        self.assertEqual(config.rules["00"].threshold, Decimal("-0.04"))
        self.assertEqual(config.rules["01"].threshold, Decimal("-0.09"))
        self.assertEqual(config.rules["10"].threshold, Decimal("0.02"))
        self.assertEqual(config.rules["11"].threshold, Decimal("0.02"))

    def test_all_afternoon_m_t_and_a_t_combinations(self) -> None:
        config = self._fixed_timing_config()
        decision_none = classify_return(
            config, AFTERNOON_STAGE, Decimal("-0.031809")
        )
        decision_10 = classify_return(
            config, AFTERNOON_STAGE, Decimal("-0.031808")
        )
        decision_11 = classify_return(
            config, AFTERNOON_STAGE, Decimal("-0.027630")
        )
        cases = (
            (NO_SIGNAL, decision_none, "0", "0", "0", NO_SIGNAL),
            (NO_SIGNAL, decision_10, "0", "0.30", "0.240", "10"),
            (NO_SIGNAL, decision_11, "0", "0.45", "0.360", "11"),
            ("00", decision_none, "0.42", "0", "0.336", "00"),
            ("00", decision_10, "0.42", "0.30", "0.576", "00+10"),
            ("00", decision_11, "0.42", "0.45", "0.696", "00+11"),
            ("01", decision_none, "0.55", "0", "0.440", "01"),
            ("01", decision_10, "0.55", "0.30", "0.680", "01+10"),
            ("01", decision_11, "0.55", "0.45", "0.800", "01+11"),
        )

        for morning_code, afternoon_decision, m_t, a_t, expected, combined in cases:
            with self.subTest(morning_code=morning_code, a_t=afternoon_decision.code):
                result = calculate_afternoon_position(
                    config, afternoon_decision, morning_code
                )
                self.assertEqual(result.base_component, Decimal(m_t))
                self.assertEqual(result.current_component, Decimal(a_t))
                self.assertEqual(result.target_position, Decimal(expected))
                self.assertEqual(result.combined_state, combined)
                self.assertEqual(result.carry_forward_code, afternoon_decision.code)
                self.assertEqual(
                    result.carry_forward_component, afternoon_decision.component
                )

    def test_one_minute_mean_is_per_symbol_then_cross_sectional(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("000001", "000001.SZ", "SZ", Decimal("20"), 3),
        )
        observations = {
            "600000.SH": (
                QuoteObservation(
                    "600000.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("9"), Decimal("10")
                ),
                QuoteObservation(
                    "600000.SH", "09:35:00.000", 34_500_000, 2,
                    Decimal("999"), Decimal("10")
                ),
                QuoteObservation(
                    "600000.SH", "09:35:00.000", 34_500_000, 3,
                    Decimal("11"), Decimal("10")
                ),
            ),
            "000001.SZ": (
                QuoteObservation(
                    "000001.SZ", "09:34:35.000", 34_475_000, 4,
                    Decimal("18"), Decimal("20")
                ),
                QuoteObservation(
                    "000001.SZ", "09:35:05.000", 34_505_000, 5,
                    Decimal("20"), Decimal("20")
                ),
            ),
        }

        result = calculate_mean_return(
            references, observations, minimum_samples_per_symbol=2
        )

        by_symbol = {item.symbol: item for item in result.securities}
        self.assertEqual(by_symbol["600000.SH"].average_price, Decimal("10"))
        self.assertEqual(by_symbol["600000.SH"].sample_count, 2)
        self.assertEqual(
            by_symbol["600000.SH"].close_price_source, "reference_signal"
        )
        self.assertEqual(by_symbol["000001.SZ"].average_price, Decimal("19"))
        self.assertEqual(by_symbol["000001.SZ"].minute_return, Decimal("-0.05"))
        self.assertEqual(result.mean_return, Decimal("-0.025"))
        self.assertEqual(result.missing_observation_symbols, ())
        self.assertEqual(result.no_valid_price_symbols, ())

    def test_missing_observation_is_excluded_from_cross_sectional_mean(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("000001", "000001.SZ", "SZ", Decimal("20"), 3),
        )
        observations = {
            "600000.SH": (
                QuoteObservation(
                    "600000.SH", "13:08:30.000", 47_310_000, 1,
                    Decimal("11"), Decimal("10")
                ),
            ),
        }

        result = calculate_mean_return(
            references,
            observations,
            minimum_valid_symbol_ratio=Decimal("0.5"),
        )

        self.assertEqual(result.mean_return, Decimal("0.1"))
        self.assertEqual(
            [item.symbol for item in result.securities], ["600000.SH"]
        )
        self.assertEqual(result.missing_observation_symbols, ("000001.SZ",))
        self.assertEqual(result.valid_symbol_ratio, Decimal("0.5"))
        self.assertEqual(result.minimum_valid_symbol_ratio, Decimal("0.5"))

    def test_all_missing_observations_are_rejected(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("000001", "000001.SZ", "SZ", Decimal("20"), 3),
        )

        with self.assertRaisesRegex(
            ValueError, r"valid symbol coverage 0/2 \(0\) is below required 0.8"
        ):
            calculate_mean_return(references, {})

    def test_symbol_without_a_positive_price_is_excluded(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("002084", "002084.SZ", "SZ", Decimal("5"), 3),
        )
        observations = {
            "600000.SH": (
                QuoteObservation(
                    "600000.SH", "13:08:30.000", 47_310_000, 1,
                    Decimal("11"), Decimal("10")
                ),
            ),
            "002084.SZ": (
                QuoteObservation(
                    "002084.SZ", "13:08:30.000", 47_310_000, 2,
                    Decimal("0"), Decimal("5")
                ),
            ),
        }

        result = calculate_mean_return(
            references,
            observations,
            minimum_valid_symbol_ratio=Decimal("0.5"),
        )

        self.assertEqual(result.mean_return, Decimal("0.1"))
        self.assertEqual(result.no_valid_price_symbols, ("002084.SZ",))

    def test_exactly_eighty_percent_valid_symbols_is_accepted(self) -> None:
        references = tuple(
            SecurityReference(
                f"00000{index}", f"00000{index}.SZ", "SZ", Decimal("10"), index
            )
            for index in range(1, 6)
        )
        observations = {
            item.symbol: (
                QuoteObservation(
                    item.symbol, "13:08:30.000", 47_310_000, index,
                    Decimal("10"), Decimal("10")
                ),
            )
            for index, item in enumerate(references[:4], start=1)
        }

        result = calculate_mean_return(references, observations)

        self.assertEqual(len(result.securities), 4)
        self.assertEqual(result.valid_symbol_ratio, Decimal("0.8"))
        self.assertEqual(result.minimum_valid_symbol_ratio, Decimal("0.8"))

    def test_below_eighty_percent_valid_symbols_is_rejected(self) -> None:
        references = tuple(
            SecurityReference(
                f"00000{index}", f"00000{index}.SZ", "SZ", Decimal("10"), index
            )
            for index in range(1, 6)
        )
        observations = {
            item.symbol: (
                QuoteObservation(
                    item.symbol, "13:08:30.000", 47_310_000, index,
                    Decimal("10"), Decimal("10")
                ),
            )
            for index, item in enumerate(references[:3], start=1)
        }

        with self.assertRaisesRegex(
            ValueError, r"valid symbol coverage 3/5 \(0.6\) is below required 0.8"
        ):
            calculate_mean_return(references, observations)

    def test_reference_close_is_used_when_mdl_previous_close_differs(self) -> None:
        references = (
            SecurityReference(
                "600824", "600824.SH", "SH", Decimal("3.6"), 2
            ),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("3.6"), Decimal("3.570")
                ),
            ),
        }

        result = calculate_mean_return(references, observations)

        security = result.securities[0]
        self.assertEqual(security.close_price, Decimal("3.6"))
        self.assertEqual(security.close_price_source, "reference_signal")
        self.assertEqual(security.minute_return, Decimal("0"))

    def test_mdl_previous_close_policy_ignores_reference_close(self) -> None:
        references = (
            SecurityReference(
                "600824", "600824.SH", "SH", Decimal("3.6"), 2
            ),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("3.6"), Decimal("3.570")
                ),
            ),
        }

        result = calculate_mean_return(
            references,
            observations,
            reference_price_policy=MDL_PREVIOUS_CLOSE_REQUIRED,
        )

        security = result.securities[0]
        self.assertEqual(security.close_price, Decimal("3.570"))
        self.assertEqual(security.close_price_source, "mdl_previous_close")
        self.assertEqual(
            security.minute_return,
            Decimal("3.6") / Decimal("3.570") - Decimal(1),
        )

    def test_mdl_previous_close_required_does_not_fall_back_to_csv(self) -> None:
        references = (
            SecurityReference(
                "600824", "600824.SH", "SH", Decimal("3.6"), 2
            ),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("3.6"), None
                ),
            ),
        }

        with self.assertRaisesRegex(
            ValueError, "MDL PreCloPrice must be one consistent positive value"
        ):
            calculate_mean_return(
                references,
                observations,
                reference_price_policy=MDL_PREVIOUS_CLOSE_REQUIRED,
            )

    def test_reference_close_required_does_not_fall_back_to_mdl(self) -> None:
        references = (
            SecurityReference("600824", "600824.SH", "SH", None, 2),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "13:08:30.000", 47_310_000, 1,
                    Decimal("3.6"), Decimal("3.570")
                ),
            ),
        }

        with self.assertRaisesRegex(
            ValueError, "reference signal close_price is required"
        ):
            calculate_mean_return(
                references,
                observations,
                reference_price_policy=REFERENCE_SIGNAL_CLOSE_REQUIRED,
            )

    def test_missing_reference_close_falls_back_to_mdl_previous_close(self) -> None:
        references = (
            SecurityReference("600824", "600824.SH", "SH", None, 2),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("3.6"), Decimal("3.570")
                ),
            ),
        }

        result = calculate_mean_return(references, observations)

        security = result.securities[0]
        self.assertEqual(security.close_price, Decimal("3.570"))
        self.assertEqual(security.close_price_source, "mdl_previous_close")
        self.assertEqual(
            security.minute_return,
            Decimal("3.6") / Decimal("3.570") - Decimal(1),
        )

    def test_missing_reference_close_rejects_inconsistent_mdl_values(self) -> None:
        references = (
            SecurityReference("600824", "600824.SH", "SH", None, 2),
        )
        observations = {
            "600824.SH": (
                QuoteObservation(
                    "600824.SH", "09:34:30.000", 34_470_000, 1,
                    Decimal("3.6"), Decimal("3.570")
                ),
                QuoteObservation(
                    "600824.SH", "09:34:31.000", 34_471_000, 2,
                    Decimal("3.6"), Decimal("3.580")
                ),
            ),
        }

        with self.assertRaisesRegex(ValueError, "consistent positive value"):
            calculate_mean_return(references, observations)

    def test_reference_loader_accepts_missing_close_price(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.csv"
            path.write_text(
                ",total rank,是否退市,close_price\n"
                "600000,2,False,\n"
                "000001,1,False,NaN\n",
                encoding="utf-8",
            )

            references = load_reference_universe(path, universe_size=2)

        self.assertEqual([item.close_price for item in references], [None, None])

    def test_reference_loader_can_require_close_price(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.csv"
            path.write_text(
                ",total rank,close_price\n"
                "600000,2,10\n"
                "000001,1,\n",
                encoding="utf-8",
            )

            with self.assertRaisesRegex(
                ValueError, "000001 close_price is required"
            ):
                load_reference_universe(
                    path,
                    universe_size=2,
                    require_delisted_flag=False,
                    require_close_price=True,
                )

    def test_reference_loader_can_ignore_close_price_column(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.csv"
            path.write_text(
                ",total rank,是否退市\n"
                "600000,2,False\n"
                "000001,1,False\n",
                encoding="utf-8",
            )

            references = load_reference_universe(
                path,
                universe_size=2,
                load_close_price=False,
            )

        self.assertEqual([item.close_price for item in references], [None, None])

    def test_reference_file_uses_exact_physical_top_391(self) -> None:
        rows = [",total rank,是否退市,close_price"]
        codes = []
        for index in range(392):
            code = (
                "%06d" % (600000 + index // 2)
                if index % 2 == 0
                else "%06d" % (1 + index // 2)
            )
            codes.append(code)
            # The physical top 391 satisfy their own descending-rank contract.
            # Row 392 has a larger score, proving this layer does not sort the
            # complete file and pull a later row into the selected universe.
            score = 391 - index if index < 391 else 999999
            rows.append("%s,%d,False,10" % (code, score))
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "reference.csv"
            path.write_text("\n".join(rows) + "\n", encoding="utf-8")
            references = load_reference_universe(path)

        self.assertEqual(len(references), 391)
        self.assertEqual(references[0].code, codes[0])
        self.assertEqual(references[-1].code, codes[390])
        self.assertNotIn(codes[391], {item.code for item in references})
        self.assertEqual(
            {item.exchange for item in references}, {"SH", "SZ"}
        )


class MdlMinuteSamplerTest(unittest.TestCase):
    def test_sampler_rejects_malformed_last_prices_but_keeps_valid_rows(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
        )
        specs = (
            MdlExchangeSpec(
                "SH", ".SH", "sh.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo", {}
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "sh.csv").write_text(
                "UpdateTime,SecurityID,PreCloPrice,LastPrice,SeqNo\n"
                "09:34:30.000,600000,10,9,1\n"
                "09:34:30.000,600000,10,,not-a-sequence\n"
                "09:34:31.000,600000,10,\u4e71\u7801,3\n"
                "09:34:30.000,600000,10,NaN,99\n"
                "09:34:33.000,600000,10,inf,5\n"
                "09:34:34.000,600000,10,1.2.3,6\n"
                "09:34:35.000,600000,10,11,7\n",
                encoding="utf-8",
            )

            sample = sample_mdl_minute(
                references=references,
                trade_date="20260810",
                backup_root=Path(directory),
                specs=specs,
                window=MinuteWindow("09:34:30.000", "09:35:30.000"),
            )
            result = calculate_mean_return(references, sample.observations)

        prices = [item.last_price for item in sample.observations["600000.SH"]]
        self.assertEqual(prices, [Decimal("9"), Decimal("11")])
        self.assertEqual(result.mean_return, Decimal("0"))
        self.assertEqual(sample.sources[0].matched_rows, 2)
        self.assertEqual(sample.sources[0].matched_symbols, 1)
        self.assertEqual(sample.sources[0].rejected_last_price_rows, 5)
        self.assertEqual(
            sample.sources[0].rejected_last_price_symbols, ("600000.SH",)
        )

    def test_all_malformed_prices_are_audited_as_no_valid_price(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("600001", "600001.SH", "SH", Decimal("20"), 3),
        )
        specs = (
            MdlExchangeSpec(
                "SH", ".SH", "sh.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo", {}
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "sh.csv").write_text(
                "UpdateTime,SecurityID,PreCloPrice,LastPrice,SeqNo\n"
                "09:34:30.000,600000,10,not-a-price,1\n"
                "09:34:31.000,600000,10,Infinity,2\n"
                "09:34:30.000,600001,20,22,3\n",
                encoding="utf-8",
            )

            sample = sample_mdl_minute(
                references=references,
                trade_date="20260810",
                backup_root=Path(directory),
                specs=specs,
                window=MinuteWindow("09:34:30.000", "09:35:30.000"),
            )
            result = calculate_mean_return(
                references,
                sample.observations,
                minimum_valid_symbol_ratio=Decimal("0.5"),
            )

        self.assertIn("600000.SH", sample.observations)
        self.assertEqual(sample.observations["600000.SH"], ())
        self.assertEqual(result.missing_observation_symbols, ())
        self.assertEqual(result.no_valid_price_symbols, ("600000.SH",))
        self.assertEqual(result.mean_return, Decimal("0.1"))
        self.assertEqual(sample.sources[0].matched_rows, 1)
        self.assertEqual(sample.sources[0].matched_symbols, 1)
        self.assertEqual(sample.sources[0].rejected_last_price_rows, 2)
        self.assertEqual(
            sample.sources[0].rejected_last_price_symbols, ("600000.SH",)
        )

    def test_sampler_ignores_mdl_previous_close_when_reference_exists(self) -> None:
        references = (
            SecurityReference(
                "600824", "600824.SH", "SH", Decimal("3.6"), 2
            ),
        )
        specs = (
            MdlExchangeSpec(
                "SH", ".SH", "sh.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo", {}
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "sh.csv").write_text(
                "UpdateTime,SecurityID,LastPrice,SeqNo\n"
                "09:34:30.000,600824,3.6,1\n",
                encoding="utf-8",
            )

            sample = sample_mdl_minute(
                references=references,
                trade_date="20260810",
                backup_root=Path(directory),
                specs=specs,
                window=MinuteWindow("09:34:30.000", "09:35:30.000"),
            )
            result = calculate_mean_return(references, sample.observations)

        observation = sample.observations["600824.SH"][0]
        self.assertIsNone(observation.previous_close)
        self.assertEqual(result.securities[0].close_price, Decimal("3.6"))
        self.assertEqual(
            result.securities[0].close_price_source, "reference_signal"
        )

    def test_sampler_reads_mdl_previous_close_when_policy_requires_it(self) -> None:
        references = (
            SecurityReference(
                "600824", "600824.SH", "SH", Decimal("3.6"), 2
            ),
        )
        specs = (
            MdlExchangeSpec(
                "SH", ".SH", "sh.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo", {}
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "sh.csv").write_text(
                "UpdateTime,SecurityID,PreCloPrice,LastPrice,SeqNo\n"
                "09:34:30.000,600824,3.570,3.6,1\n",
                encoding="utf-8",
            )

            sample = sample_mdl_minute(
                references=references,
                trade_date="20260810",
                backup_root=Path(directory),
                specs=specs,
                window=MinuteWindow("09:34:30.000", "09:35:30.000"),
                reference_price_policy=MDL_PREVIOUS_CLOSE_REQUIRED,
            )

        observation = sample.observations["600824.SH"][0]
        self.assertEqual(observation.previous_close, Decimal("3.570"))

    def test_sampler_reads_only_window_and_deduplicates_timestamp(self) -> None:
        references = (
            SecurityReference("600000", "600000.SH", "SH", Decimal("10"), 2),
            SecurityReference("000001", "000001.SZ", "SZ", Decimal("20"), 3),
        )
        specs = (
            MdlExchangeSpec(
                "SH", ".SH", "sh.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo", {}
            ),
            MdlExchangeSpec(
                "SZ", ".SZ", "sz.csv", "SecurityID", "LastPrice",
                "PreCloPrice", "UpdateTime", "SeqNo",
                {"MDStreamID": "010", "SecurityIDSource": "102"},
            ),
        )
        with tempfile.TemporaryDirectory() as directory:
            day_root = Path(directory) / "20260810"
            day_root.mkdir()
            (day_root / "sh.csv").write_text(
                "UpdateTime,SecurityID,PreCloPrice,LastPrice,SeqNo\n"
                "09:34:29.000,600000,10,8,1\n"
                "09:34:30.000,600000,10,9,2\n"
                "09:35:00.000,600000,10,999,3\n"
                "09:35:00.000,600000,10,11,4\n"
                "09:35:30.000,600000,10,12,5\n"
                "09:35:35.000,600000,10,13,6\n",
                encoding="utf-8",
            )
            (day_root / "sz.csv").write_text(
                "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,"
                "PreCloPrice,LastPrice,SeqNo\n"
                "09:34:35.000,900,000001,102,20,999,1\n"
                "09:34:35.000,010,000001,102 ,20,18,2\n"
                "09:35:05.000,010,000001,102 ,20,20,3\n"
                "09:35:35.000,010,000001,102 ,20,21,4\n",
                encoding="utf-8",
            )

            result = sample_mdl_minute(
                references=references,
                trade_date="20260810",
                backup_root=Path(directory),
                specs=specs,
                window=MinuteWindow("09:34:30.000", "09:35:30.000"),
            )

        sh = result.observations["600000.SH"]
        sz = result.observations["000001.SZ"]
        self.assertEqual([item.last_price for item in sh], [Decimal("9"), Decimal("11")])
        self.assertEqual([item.last_price for item in sz], [Decimal("18"), Decimal("20")])
        self.assertEqual(len(result.sources), 2)


class TimingRunnerTest(unittest.TestCase):
    def _write_fixture(
        self,
        root: Path,
        *,
        morning_prices: tuple[str, str] = ("10", "20"),
        afternoon_prices: tuple[str, str] = ("10.652", "21.304"),
        previous_afternoon_code: str = "10",
    ) -> argparse.Namespace:
        signal = root / "2026-08-06_signal_close_t5_remove_tui.csv"
        signal.write_text(
            ",total rank,是否退市,close_price,limit_up_price\n"
            "600000,1.0,False,10,11\n"
            "000001,0.9,False,20,22\n",
            encoding="utf-8",
        )
        (root / "2026-08-07_signal_noon_type0_basic_risk_control.csv").write_text(
            ",total rank,close_price\n"
            "600000,1.0,11\n"
            "000001,0.9,22\n",
            encoding="utf-8",
        )
        backup_root = root / "backup"
        day_root = backup_root / "20260810"
        day_root.mkdir(parents=True)
        (day_root / "sh.csv").write_text(
            "UpdateTime,SecurityID,PreCloPrice,LastPrice,SeqNo\n"
            f"09:34:30.000,600000,10,{morning_prices[0]},1\n"
            f"09:35:00.000,600000,10,{morning_prices[0]},2\n"
            f"13:08:30.000,600000,10,{afternoon_prices[0]},3\n"
            f"13:09:00.000,600000,10,{afternoon_prices[0]},4\n",
            encoding="utf-8",
        )
        (day_root / "sz.csv").write_text(
            "UpdateTime,MDStreamID,SecurityID,SecurityIDSource,"
            "PreCloPrice,LastPrice,SeqNo\n"
            f"09:34:30.000,010,000001,102,20,{morning_prices[1]},1\n"
            f"09:35:00.000,010,000001,102,20,{morning_prices[1]},2\n"
            f"13:08:30.000,010,000001,102,20,{afternoon_prices[1]},3\n"
            f"13:09:00.000,010,000001,102,20,{afternoon_prices[1]},4\n",
            encoding="utf-8",
        )
        position_config = root / "position.json"
        position_config.write_text(
            json.dumps(
                {
                    "price": {
                        "current": {
                            "provider": "mdl_backup",
                            "backup_root": str(backup_root),
                            "encoding": "utf-8",
                            "shanghai": {
                                "filename": "sh.csv",
                                "security_column": "SecurityID",
                                "price_column": "LastPrice",
                                "time_column": "UpdateTime",
                                "sequence_column": "SeqNo",
                                "filters": {},
                            },
                            "shenzhen": {
                                "filename": "sz.csv",
                                "security_column": "SecurityID",
                                "price_column": "LastPrice",
                                "time_column": "UpdateTime",
                                "sequence_column": "SeqNo",
                                "filters": {
                                    "MDStreamID": "010",
                                    "SecurityIDSource": "102",
                                },
                            },
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        timing_config = root / "ti_config"
        timing_config.write_text(
            "00 -0.091489 0.42\n"
            "01 -0.041374 0.55\n"
            "10 -0.031808 0.30\n"
            "11 -0.027630 0.45\n"
            "0.8\n",
            encoding="utf-8",
        )
        return argparse.Namespace(
            stage=MORNING_STAGE,
            trade_date="20260810",
            signal=signal,
            timing_config=timing_config,
            position_config=position_config,
            backup_root=None,
            state_root=root / "state",
            audit_root=root / "audit",
            position_output_root=root / "positions",
            universe_size=2,
            min_samples_per_symbol=2,
            previous_afternoon_code=previous_afternoon_code,
            initialize_afternoon=False,
            initial_morning_signal=None,
        )

    @staticmethod
    def _run_both_stages(
        args: argparse.Namespace, root: Path
    ) -> tuple[dict[str, object], dict[str, object], dict[str, object]]:
        morning = run(args)
        args.stage = AFTERNOON_STAGE
        args.signal = (
            root / "2026-08-07_signal_noon_type0_basic_risk_control.csv"
        )
        args.previous_afternoon_code = None
        afternoon = run(args)
        state = json.loads((root / "state" / "20260810.json").read_text())
        return morning, afternoon, state

    def test_morning_and_afternoon_state_and_position_outputs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root)

            morning, afternoon, state = self._run_both_stages(args, root)
            morning_csv = (root / "positions" / "20260810_timing.csv").read_text()
            afternoon_csv = (
                root / "positions" / "20260810_1310_timing.csv"
            ).read_text()
            afternoon_row = next(csv.DictReader(io.StringIO(afternoon_csv)))
            morning_audit = json.loads(
                (root / "audit" / "20260810_0936_timing.json").read_text()
            )
            afternoon_audit = json.loads(
                (root / "audit" / "20260810_1310_timing.json").read_text()
            )
            committed_morning = load_committed_timing_signal(
                position_path=root / "positions" / "20260810_0936_timing.csv",
                state_path=root / "state" / "20260810.json",
                audit_path=root / "audit" / "20260810_0936_timing.json",
                trade_date=pd.Timestamp("2026-08-10"),
                stage="0936",
            )
            committed_afternoon = load_committed_timing_signal(
                position_path=root / "positions" / "20260810_1310_timing.csv",
                state_path=root / "state" / "20260810.json",
                audit_path=root / "audit" / "20260810_1310_timing.json",
                trade_date=pd.Timestamp("2026-08-10"),
                stage="1310",
            )

        self.assertEqual(morning["signal_code"], "01")
        self.assertEqual(morning["target_exposure"], "0.85")
        self.assertEqual(afternoon["signal_code"], "10")
        self.assertEqual(afternoon["target_exposure"], "0.68")
        self.assertEqual(
            (afternoon["m_t"], afternoon["a_t"], afternoon["multiplier"]),
            ("0.55", "0.3", "0.8"),
        )
        self.assertEqual(state["carry_forward"], {"code": "10", "component": "0.3"})
        self.assertEqual(
            (
                state["afternoon"]["position"]["m_t"],
                state["afternoon"]["position"]["a_t"],
            ),
            ("0.55", "0.3"),
        )
        self.assertEqual(
            (afternoon_row["m_t"], afternoon_row["a_t"]), ("0.55", "0.3")
        )
        self.assertEqual(state["afternoon"]["signal_date"], "20260807")
        self.assertEqual(state["morning"]["signal_date"], "20260806")
        self.assertEqual(
            state["morning"]["reference_price_type"],
            "second_prior_session_close",
        )
        self.assertEqual(
            state["afternoon"]["reference_price_type"],
            "prior_session_noon_close",
        )
        self.assertEqual(
            state["morning"]["return_reference_price_policy"],
            MDL_PREVIOUS_CLOSE_REQUIRED,
        )
        self.assertEqual(
            state["afternoon"]["return_reference_price_policy"],
            REFERENCE_SIGNAL_CLOSE_REQUIRED,
        )
        self.assertEqual(
            morning_audit["return_calculation"]["close_price_source_counts"],
            {"mdl_previous_close": 2, "reference_signal": 0},
        )
        self.assertEqual(
            afternoon_audit["return_calculation"]["close_price_source_counts"],
            {"mdl_previous_close": 0, "reference_signal": 2},
        )
        self.assertEqual(
            afternoon_audit["return_calculation"]["mean_return"],
            "-0.0316363636363636363636363636",
        )
        self.assertIn("target_exposure", morning_csv)
        self.assertIn("0.85", morning_csv)
        self.assertIn("0.68", afternoon_csv)
        self.assertEqual(str(committed_morning.target_exposure), "0.85")
        self.assertEqual(str(committed_afternoon.target_exposure), "0.68")

    def test_morning_run_uses_mdl_previous_close_when_csv_differs(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root)
            args.signal.write_text(
                ",total rank,是否退市,close_price,limit_up_price\n"
                "600000,1.0,False,not-used,11\n"
                "000001,0.9,False,,22\n",
                encoding="utf-8",
            )

            result = run(args)
            audit = json.loads(
                (root / "audit" / "20260810_0936_timing.json").read_text()
            )

        self.assertEqual(result["mean_return"], "0")
        self.assertEqual(
            audit["sample_window"]["return_reference_price_policy"],
            MDL_PREVIOUS_CLOSE_REQUIRED,
        )
        self.assertEqual(
            [
                item["close_price"]
                for item in audit["return_calculation"]["securities"]
            ],
            ["10", "20"],
        )
        self.assertEqual(
            {
                item["close_price_source"]
                for item in audit["return_calculation"]["securities"]
            },
            {"mdl_previous_close"},
        )

    def test_afternoon_run_requires_csv_close_without_mdl_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root)
            run(args)
            afternoon_signal = (
                root / "2026-08-07_signal_noon_type0_basic_risk_control.csv"
            )
            afternoon_signal.write_text(
                ",total rank,close_price\n"
                "600000,1.0,11\n"
                "000001,0.9,\n",
                encoding="utf-8",
            )
            args.stage = AFTERNOON_STAGE
            args.signal = afternoon_signal
            args.previous_afternoon_code = None

            with self.assertRaisesRegex(
                ValueError, "000001 close_price is required"
            ):
                run(args)

    def test_manual_morning_uses_configured_position_without_market_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root, previous_afternoon_code="10")
            args.timing_config.write_text(
                "00 -0.059334 0.44\n"
                "01 -0.063586 0.55\n"
                "10 -0.016698 0.25\n"
                "11 0.0159969 0.45\n"
                "0.9\n",
                encoding="utf-8",
            )
            args.signal = root / "missing_reference_signal.csv"
            args.position_config = root / "missing_position_config.json"
            manual_args = argparse.Namespace(
                trade_date=args.trade_date,
                signal_code="01",
                reason="MDL/msg CSV anomaly; operator selected code 01",
                timing_config=args.timing_config,
                state_root=args.state_root,
                audit_root=args.audit_root,
                position_output_root=args.position_output_root,
                previous_afternoon_code=args.previous_afternoon_code,
            )

            result = run_manual(manual_args)
            state_path = root / "state" / "20260810.json"
            audit_path = root / "audit" / "20260810_0936_timing.json"
            position_path = root / "positions" / "20260810_0936_timing.csv"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            audit = json.loads(audit_path.read_text(encoding="utf-8"))
            row = next(
                csv.DictReader(
                    io.StringIO(position_path.read_text(encoding="utf-8"))
                )
            )
            committed = load_committed_timing_signal(
                position_path=position_path,
                state_path=state_path,
                audit_path=audit_path,
                trade_date=pd.Timestamp("2026-08-10"),
                stage="0936",
            )

        self.assertEqual(result["input_mode"], "manual_signal_code")
        self.assertEqual(result["signal_code"], "01")
        self.assertEqual(result["combined_state"], "10+01")
        self.assertEqual(result["target_exposure"], "0.8")
        self.assertIsNone(result["mean_return"])
        self.assertEqual(state["morning"]["input_mode"], "manual_signal_code")
        self.assertIsNone(state["morning"]["mean_return"])
        self.assertFalse(
            state["morning"]["manual_override"]["market_data_used"]
        )
        self.assertEqual(audit["input_mode"], "manual_signal_code")
        self.assertEqual(
            audit["return_calculation"]["status"],
            "not_used_manual_override",
        )
        self.assertIsNone(audit["return_calculation"]["mean_return"])
        self.assertIsNone(audit["sources"]["reference_signal"])
        self.assertEqual(audit["sources"]["mdl"], [])
        self.assertEqual(row["mean_return"], "")
        self.assertEqual(row["input_mode"], "manual_signal_code")
        self.assertEqual(row["base_component"], "0.25")
        self.assertEqual(row["current_component"], "0.55")
        self.assertEqual(str(committed.raw_position), "0.8")
        self.assertEqual(str(committed.target_exposure), "0.8")
        self.assertIsNone(committed.mean_return)
        self.assertEqual(committed.input_mode, "manual_signal_code")

    def test_run_audits_ignored_missing_observations(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root)
            args.min_valid_symbol_ratio = Decimal("0.5")
            sz_path = root / "backup" / "20260810" / "sz.csv"
            lines = sz_path.read_text(encoding="utf-8").splitlines()
            sz_path.write_text(
                "\n".join([lines[0], *lines[3:]]) + "\n",
                encoding="utf-8",
            )

            result = run(args)
            audit = json.loads(
                (root / "audit" / "20260810_0936_timing.json").read_text(
                    encoding="utf-8"
                )
            )

        coverage = audit["return_calculation"]
        self.assertEqual(coverage["reference_security_count"], 2)
        self.assertEqual(coverage["security_count"], 1)
        self.assertEqual(coverage["valid_symbol_ratio"], "0.5")
        self.assertEqual(coverage["minimum_valid_symbol_ratio"], "0.5")
        self.assertEqual(coverage["ignored_security_count"], 1)
        self.assertEqual(coverage["ignored_missing_observation_count"], 1)
        self.assertEqual(
            coverage["ignored_missing_observation_symbols"], ["000001.SZ"]
        )
        self.assertEqual(coverage["ignored_no_valid_price_count"], 0)
        self.assertEqual(coverage["ignored_no_valid_price_symbols"], [])
        self.assertEqual(coverage["ignored_insufficient_sample_count"], 0)
        self.assertEqual(coverage["ignored_insufficient_sample_symbols"], [])
        self.assertEqual(result["ignored_missing_observation_count"], 1)
        self.assertEqual(
            result["ignored_missing_observation_symbols"], ["000001.SZ"]
        )
        self.assertEqual(result["valid_symbol_ratio"], "0.5")
        self.assertEqual(result["minimum_valid_symbol_ratio"], "0.5")

    def test_run_audits_rejected_last_prices_and_keeps_valid_symbols(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root, morning_prices=("NaN", "20"))
            args.min_valid_symbol_ratio = Decimal("0.5")

            result = run(args)
            audit = json.loads(
                (root / "audit" / "20260810_0936_timing.json").read_text(
                    encoding="utf-8"
                )
            )

        coverage = audit["return_calculation"]
        self.assertEqual(coverage["security_count"], 1)
        self.assertEqual(coverage["valid_symbol_ratio"], "0.5")
        self.assertEqual(coverage["ignored_missing_observation_symbols"], [])
        self.assertEqual(
            coverage["ignored_no_valid_price_symbols"], ["600000.SH"]
        )
        sources = {item["exchange"]: item for item in audit["sources"]["mdl"]}
        self.assertEqual(sources["SH"]["matched_rows"], 0)
        self.assertEqual(sources["SH"]["matched_symbols"], 0)
        self.assertEqual(sources["SH"]["rejected_last_price_rows"], 2)
        self.assertEqual(
            sources["SH"]["rejected_last_price_symbols"], ["600000.SH"]
        )
        self.assertEqual(sources["SZ"]["rejected_last_price_rows"], 0)
        self.assertEqual(sources["SZ"]["rejected_last_price_symbols"], [])
        self.assertEqual(result["ignored_no_valid_price_symbols"], ["600000.SH"])

    def test_afternoon_only_initialization_commits_next_session_carry(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(root)
            args.stage = AFTERNOON_STAGE
            args.signal = (
                root / "2026-08-07_signal_noon_type0_basic_risk_control.csv"
            )
            args.previous_afternoon_code = None
            args.initialize_afternoon = True
            args.initial_morning_signal = (
                root / "2026-08-06_signal_close_t5_remove_tui.csv"
            )

            result = run(args)
            state_path = root / "state" / "20260810.json"
            state = json.loads(state_path.read_text(encoding="utf-8"))
            committed = load_committed_timing_signal(
                position_path=root / "positions" / "20260810_1310_timing.csv",
                state_path=state_path,
                audit_path=root / "audit" / "20260810_1310_timing.json",
                trade_date=pd.Timestamp("2026-08-10"),
                stage="1310",
            )
            next_code, source = _previous_afternoon_code(
                previous_state_path=state_path,
                expected_date=pd.Timestamp("2026-08-10"),
                bootstrap_code=None,
            )

        self.assertNotIn("morning", state)
        self.assertEqual(
            state["initialization"]["type"], "afternoon_only_bootstrap"
        )
        self.assertFalse(state["initialization"]["published_morning_stage"])
        self.assertEqual(
            state["initialization"]["morning_observation"]["decision"]["code"],
            "01",
        )
        self.assertEqual(state["carry_forward"], {"code": "10", "component": "0.3"})
        self.assertEqual(result["initialization_mode"], "afternoon_only_bootstrap")
        self.assertEqual(str(committed.target_exposure), "0.68")
        self.assertEqual((next_code, source["type"]), ("10", "prior_session_state"))

    def test_no_morning_signal_with_afternoon_10_outputs_point_24(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(
                root,
                morning_prices=("9", "18"),
                previous_afternoon_code=NO_SIGNAL,
            )

            morning, afternoon, state = self._run_both_stages(args, root)
            afternoon_csv = (
                root / "positions" / "20260810_1310_timing.csv"
            ).read_text()
            afternoon_row = next(csv.DictReader(io.StringIO(afternoon_csv)))

        self.assertEqual((morning["signal_code"], morning["target_exposure"]), (NO_SIGNAL, "0"))
        self.assertEqual(
            (afternoon["signal_code"], afternoon["m_t"], afternoon["a_t"]),
            ("10", "0", "0.3"),
        )
        self.assertEqual(afternoon["target_exposure"], "0.24")
        self.assertEqual(afternoon_row["target_exposure"], "0.24")
        self.assertEqual(state["carry_forward"], {"code": "10", "component": "0.3"})

    def test_morning_01_with_no_afternoon_signal_outputs_point_44(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            args = self._write_fixture(
                root,
                afternoon_prices=("10.56", "21.12"),
            )

            morning, afternoon, state = self._run_both_stages(args, root)
            afternoon_csv = (
                root / "positions" / "20260810_1310_timing.csv"
            ).read_text()
            afternoon_row = next(csv.DictReader(io.StringIO(afternoon_csv)))

        self.assertEqual(morning["signal_code"], "01")
        self.assertEqual(
            (afternoon["signal_code"], afternoon["m_t"], afternoon["a_t"]),
            (NO_SIGNAL, "0.55", "0"),
        )
        self.assertEqual(afternoon["target_exposure"], "0.44")
        self.assertEqual(afternoon_row["target_exposure"], "0.44")
        self.assertEqual(state["carry_forward"], {"code": NO_SIGNAL, "component": "0"})


if __name__ == "__main__":
    unittest.main()
