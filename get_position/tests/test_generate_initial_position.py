from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import pandas as pd

from get_position.generate_initial_position import (
    allocate_initial_positions,
    build_limits,
    load_signal,
    position_output,
    prepare_candidates,
)


class InitialPositionTest(unittest.TestCase):
    def test_default_limits_target_seventy_percent_investment(self) -> None:
        limits = build_limits()

        self.assertEqual(limits.capital_cents, 1_000_000_000)
        self.assertEqual(limits.target_cents, 700_000_000)

    def test_signal_descending_allocation_respects_all_caps(self) -> None:
        limits = build_limits(
            capital="100000",
            invest_ratio="0.018",
            max_security_weight="0.005",
            max_industry_weight="0.01",
            lot_size=100,
        )
        candidates = pd.DataFrame(
            {
                "symbol": [
                    "000001.SZ",
                    "000002.SZ",
                    "000003.SZ",
                    "600001.SH",
                    "600002.SH",
                ],
                "signal": [5.0, 4.0, 3.0, 2.0, 1.0],
                "price_cents": [100, 100, 100, 100, 100],
                "industry": ["Banks", "Banks", "Banks", "Media", "Media"],
            }
        )

        positions, industry_used, remaining = allocate_initial_positions(
            candidates, limits
        )

        self.assertEqual(remaining, 0)
        self.assertEqual(positions["market_value_cents"].sum(), 180_000)
        self.assertLessEqual(positions["market_value_cents"].max(), 50_000)
        self.assertTrue((positions["holding_number"] % 100 == 0).all())
        self.assertTrue((positions["holding_number"] >= 100).all())
        self.assertTrue(all(value <= 100_000 for value in industry_used.values()))
        self.assertNotIn("000003.SZ", set(positions["symbol"]))

        output = position_output(positions, pd.Timestamp("2026-08-10"), 10_000_000)
        self.assertEqual(
            list(output.columns), ["symbol", "weight", "holding_number", "date"]
        )
        self.assertAlmostEqual(output["weight"].sum(), 0.018)
        self.assertEqual(set(output["date"]), {"20260810"})

    def test_prepare_candidates_rejects_missing_inputs_and_expensive_lot(self) -> None:
        limits = build_limits()
        signal = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ"],
                "signal": [4.0, 3.0, 2.0, 1.0],
            }
        )
        market = pd.DataFrame(
            {
                "symbol": ["000001.SZ", "000002.SZ", "000003.SZ"],
                "market_present": [True, True, True],
                "price": [10.0, 600.0, 10.0],
                "price_cents": pd.Series([1000, 60000, 1000], dtype="Int64"),
                "industry": ["Banks", "Media", pd.NA],
                "industry_match_count": [1, 1, 0],
            }
        )

        candidates, stats = prepare_candidates(signal, market, limits)

        self.assertEqual(candidates["symbol"].tolist(), ["000001.SZ"])
        self.assertEqual(stats["missing_market"], 1)
        self.assertEqual(stats["missing_industry"], 1)
        self.assertEqual(stats["one_lot_over_security_cap"], 1)
        self.assertEqual(stats["eligible"], 1)

    def test_loads_one_row_wide_signal(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "signal.csv"
            pd.DataFrame(
                {
                    "date": [20260810],
                    "000001.SZ": [0.2],
                    "600000.SH": [float("nan")],
                }
            ).to_csv(path, index=False)

            signal_date, signal, stats = load_signal(path)

        self.assertEqual(signal_date, pd.Timestamp("2026-08-10"))
        self.assertEqual(
            signal.to_dict("records"), [{"symbol": "000001.SZ", "signal": 0.2}]
        )
        self.assertEqual(stats["columns"], 2)
        self.assertEqual(stats["finite_signals"], 1)
        self.assertEqual(stats["non_finite_signals"], 1)


if __name__ == "__main__":
    unittest.main()
