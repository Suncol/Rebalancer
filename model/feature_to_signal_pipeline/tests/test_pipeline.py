from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from feature_to_signal.artifacts import atomic_csv, atomic_parquet, signal_to_wide
from feature_to_signal.data import align_index_to_feature_codes
from feature_to_signal.labels import prepare_baseline_labels
from feature_to_signal.modeling import (
    align_features_to_model,
    select_train_dates,
    train_daily_model,
)
from feature_to_signal.universe import (
    UniverseMismatchError,
    label_calendar_gaps,
    reconcile_universes,
)
from feature_to_signal.walk_forward import (
    build_walk_forward_schedule,
    predict_walk_forward_batch,
    predict_walk_forward_day,
    train_walk_forward_step,
)


def make_index(date: str, count: int, start: int = 0) -> pd.MultiIndex:
    codes = ["%06d.SZ" % i for i in range(start, start + count)]
    return pd.MultiIndex.from_arrays(
        [[pd.Timestamp(date)] * count, codes], names=["date", "stockcode"]
    )


class UniverseTests(unittest.TestCase):
    def test_filter_codes_align_to_feature_suffixes(self) -> None:
        index = pd.MultiIndex.from_arrays(
            [
                [pd.Timestamp("2026-08-05"), pd.Timestamp("2026-08-05")],
                [1, "600000"],
            ],
            names=["date", "stockcode"],
        )
        aligned = align_index_to_feature_codes(
            index, ["000001.SZ", "600000.SH"]
        )
        self.assertEqual(
            list(aligned.get_level_values("stockcode")),
            ["000001.SZ", "600000.SH"],
        )

    def test_29_stock_difference_uses_intersection(self) -> None:
        feature = make_index("2026-08-05", 100)
        filt = make_index("2026-08-05", 71)
        result = reconcile_universes(feature, filt, max_daily_diff=30)
        self.assertEqual(result.reproduction_mode, "compatible_intersection")
        self.assertEqual(len(result.effective_index), 71)
        self.assertEqual(int(result.report.loc[0, "diff_count"]), 29)
        self.assertEqual(
            result.report.loc[0, "action"], "intersection_below_threshold"
        )

    def test_30_stock_difference_stops(self) -> None:
        feature = make_index("2026-08-05", 100)
        filt = make_index("2026-08-05", 70)
        with self.assertRaises(UniverseMismatchError) as caught:
            reconcile_universes(feature, filt, max_daily_diff=30)
        self.assertEqual(int(caught.exception.report.loc[0, "diff_count"]), 30)

    def test_calendar_gap_detects_whole_missing_feature_day(self) -> None:
        feature_dates = pd.DatetimeIndex(["2026-07-09", "2026-07-13"])
        returns = pd.DataFrame(
            {"000001.SZ": [0.1, 0.2, 0.3]},
            index=pd.to_datetime(["2026-07-09", "2026-07-10", "2026-07-13"]),
        )
        gaps = label_calendar_gaps(feature_dates, returns, pd.Timestamp("2026-07-13"))
        self.assertEqual(list(gaps), [pd.Timestamp("2026-07-10")])


class LabelAndModelTests(unittest.TestCase):
    def test_daily_label_zscore_ddof_zero(self) -> None:
        dates = pd.DatetimeIndex(["2026-01-01", "2026-01-02"])
        codes = ["000001.SZ", "000002.SZ", "000003.SZ"]
        index = pd.MultiIndex.from_product(
            [dates, codes], names=["date", "stockcode"]
        )
        returns = pd.DataFrame(
            [[1.0, 2.0, 3.0], [2.0, 4.0, 8.0]], index=dates, columns=codes
        )
        label, quality = prepare_baseline_labels(returns, index, dates)
        wide = label.unstack()
        np.testing.assert_allclose(wide.mean(axis=1), 0.0, atol=1e-12)
        np.testing.assert_allclose(wide.std(axis=1, ddof=0), 1.0, atol=1e-12)
        self.assertEqual(quality["ddof"], 0)

    def test_train_date_purge(self) -> None:
        dates = pd.date_range("2026-01-01", periods=10, freq="B")
        train, purge = select_train_dates(dates, dates[-1], 2)
        self.assertEqual(len(train), 7)
        self.assertEqual(list(purge), list(dates[-3:-1]))

    def test_lightgbm_train_predict_smoke(self) -> None:
        rng = np.random.default_rng(42)
        dates = pd.date_range("2026-01-01", periods=8, freq="B")
        codes = ["%06d.SZ" % i for i in range(60)]
        index = pd.MultiIndex.from_product(
            [dates, codes], names=["date", "stockcode"]
        )
        factors = pd.DataFrame(
            rng.normal(size=(len(index), 3)).astype(np.float32),
            index=index,
            columns=["f1", "f2", "f3"],
        )
        raw = 0.5 * factors["f1"] - 0.2 * factors["f2"] + rng.normal(
            scale=0.1, size=len(index)
        )
        returns = raw.unstack()
        label, _ = prepare_baseline_labels(returns, index, dates)
        result = train_daily_model(
            factors,
            label,
            dates[-1],
            label_leak_days=1,
            seed=42,
            n_jobs=1,
            num_boost_round=20,
            early_stopping_rounds=3,
        )
        self.assertEqual(len(result.signal), 60)
        self.assertEqual(result.signal.isna().sum(), 0)
        aligned, schema = align_features_to_model(factors.loc[dates[-1]], result.model)
        self.assertEqual(list(aligned.columns), ["f1", "f2", "f3"])
        self.assertEqual(schema["missing"], [])

    def test_atomic_signal_output(self) -> None:
        index = make_index("2026-08-05", 2)
        signal = pd.Series([0.1, -0.2], index=index, name="signal")
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "signal.parquet"
            atomic_parquet(signal_to_wide(signal), path)
            saved = pd.read_parquet(path)
            self.assertEqual(len(saved), 1)
            self.assertIn("date", saved.columns)

    def test_atomic_csv_output(self) -> None:
        frame = pd.DataFrame({"date": ["2026-08-05"], "ic": [0.04]})
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "ic.csv"
            atomic_csv(frame, path)
            saved = pd.read_csv(path)
            pd.testing.assert_frame_equal(saved, frame)


class WalkForwardTests(unittest.TestCase):
    def test_schedule_starts_on_day_100_and_predicts_every_day(self) -> None:
        dates = pd.date_range("2024-01-01", periods=125, freq="B")
        schedule = build_walk_forward_schedule(
            dates, warmup_days=100, retrain_every=10
        )
        self.assertEqual(len(schedule), 24)
        self.assertEqual(list(schedule["feature_date"]), list(dates[100:124]))
        self.assertEqual(list(schedule["signal_date"]), list(dates[101:125]))
        self.assertEqual(list(schedule["model_date"][:11]), list(dates[[99] * 10 + [109]]))
        self.assertEqual(
            list(schedule.loc[schedule["is_model_activation_day"], "model_date"]),
            list(dates[[99, 109, 119]]),
        )
        self.assertEqual(
            list(schedule.loc[schedule["is_model_activation_day"], "history_days_at_retrain"]),
            [100, 110, 120],
        )
        self.assertEqual(
            list(schedule["days_since_model_activation"][:11]),
            list(range(10)) + [0],
        )

    def test_step_first_uses_t_plus_one_features_for_t_plus_two_signal(self) -> None:
        rng = np.random.default_rng(7)
        dates = pd.date_range("2026-01-01", periods=12, freq="B")
        codes = ["%06d.SZ" % i for i in range(60)]
        index = pd.MultiIndex.from_product(
            [dates, codes], names=["date", "stockcode"]
        )
        factors = pd.DataFrame(
            rng.normal(size=(len(index), 3)).astype(np.float32),
            index=index,
            columns=["f1", "f2", "f3"],
        )
        raw = 0.5 * factors["f1"] - 0.2 * factors["f2"]
        label, _ = prepare_baseline_labels(raw.unstack(), index, dates)

        step = train_walk_forward_step(
            factors,
            label,
            model_date=dates[9],
            signal_date=dates[11],
            label_leak_days=1,
            seed=42,
            n_jobs=1,
            num_boost_round=10,
            early_stopping_rounds=3,
        )
        self.assertEqual(step.model_date, dates[9])
        self.assertEqual(step.feature_date, dates[10])
        self.assertEqual(step.signal_date, dates[11])
        self.assertEqual(
            set(step.signal.index.get_level_values("date")), {dates[11]}
        )
        self.assertEqual(len(step.signal), 60)
        self.assertLess(step.train_result.train_dates.max(), step.model_date)

    def test_step_rejects_t_plus_one_signal(self) -> None:
        dates = pd.date_range("2026-01-01", periods=8, freq="B")
        index = pd.MultiIndex.from_product(
            [dates, ["000001.SZ"]], names=["date", "stockcode"]
        )
        factors = pd.DataFrame({"f1": np.arange(len(index))}, index=index)
        label = pd.Series(np.arange(len(index)), index=index, name="label")
        with self.assertRaisesRegex(ValueError, r"T\+2"):
            train_walk_forward_step(
                factors,
                label,
                model_date=dates[5],
                signal_date=dates[6],
                label_leak_days=1,
                n_jobs=1,
                num_boost_round=2,
                early_stopping_rounds=1,
            )

    def test_latest_model_predicts_each_following_feature_day(self) -> None:
        rng = np.random.default_rng(11)
        dates = pd.date_range("2026-01-01", periods=14, freq="B")
        codes = ["%06d.SZ" % i for i in range(60)]
        index = pd.MultiIndex.from_product(
            [dates, codes], names=["date", "stockcode"]
        )
        factors = pd.DataFrame(
            rng.normal(size=(len(index), 3)).astype(np.float32),
            index=index,
            columns=["f1", "f2", "f3"],
        )
        raw = 0.5 * factors["f1"] - 0.2 * factors["f2"]
        label, _ = prepare_baseline_labels(raw.unstack(), index, dates)
        trained = train_walk_forward_step(
            factors,
            label,
            model_date=dates[9],
            signal_date=dates[11],
            label_leak_days=1,
            seed=42,
            n_jobs=1,
            num_boost_round=10,
            early_stopping_rounds=3,
        )
        prediction = predict_walk_forward_day(
            factors,
            trained.train_result.model,
            model_date=dates[9],
            feature_date=dates[11],
            signal_date=dates[12],
        )
        self.assertEqual(prediction.model_date, dates[9])
        self.assertEqual(prediction.feature_date, dates[11])
        self.assertEqual(prediction.signal_date, dates[12])
        self.assertEqual(
            set(prediction.signal.index.get_level_values("date")), {dates[12]}
        )
        self.assertEqual(len(prediction.signal), 60)

        batch_schedule = pd.DataFrame(
            {
                "feature_date": [dates[10], dates[11]],
                "signal_date": [dates[11], dates[12]],
            }
        )
        batch = predict_walk_forward_batch(
            factors,
            trained.train_result.model,
            model_date=dates[9],
            schedule=batch_schedule,
        )
        self.assertEqual(batch.model_date, dates[9])
        self.assertEqual(batch.stats["feature_dates"], 2)
        self.assertEqual(
            set(batch.signal.index.get_level_values("date")),
            {dates[11], dates[12]},
        )
        self.assertEqual(len(batch.signal), 120)

    def test_daily_prediction_rejects_future_model(self) -> None:
        dates = pd.date_range("2026-01-01", periods=3, freq="B")
        index = pd.MultiIndex.from_product(
            [dates, ["000001.SZ"]], names=["date", "stockcode"]
        )
        factors = pd.DataFrame({"f1": np.arange(len(index))}, index=index)
        with self.assertRaisesRegex(ValueError, "after its model date"):
            predict_walk_forward_day(
                factors,
                model=object(),
                model_date=dates[2],
                feature_date=dates[1],
                signal_date=dates[2],
            )


if __name__ == "__main__":
    unittest.main()
