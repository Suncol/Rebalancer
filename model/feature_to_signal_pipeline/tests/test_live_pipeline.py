from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

from feature_to_signal.config import LiveSettings, load_live_settings
from feature_to_signal.live import resolve_live_dates, select_live_training_window
from feature_to_signal.live_runner import run_with_lock
from feature_to_signal.trading_calendar import TradingCalendar


def make_feature_index(dates: pd.DatetimeIndex, count: int = 10) -> pd.MultiIndex:
    codes = ["%06d.SZ" % i for i in range(count)]
    return pd.MultiIndex.from_product(
        [dates, codes], names=["date", "stockcode"]
    )


class LiveDateTests(unittest.TestCase):
    def test_live_config_loads_business_thresholds_and_export_path(self) -> None:
        content = """\
[paths]
feature_path = /tmp/features.parquet
return_y_path = /tmp/return_y.parquet
output_root = /tmp/output
signal_export_root = /tmp/signals
[live]
min_end_label_match_ratio = 0.85
min_daily_label_match_ratio = 0.80
[training]
n_jobs = 1
[output]
save_joblib = false
"""
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "live.ini"
            path.write_text(content, encoding="utf-8")
            settings = load_live_settings(path)
        self.assertEqual(settings.min_end_label_match_ratio, 0.85)
        self.assertEqual(settings.min_daily_label_match_ratio, 0.80)
        self.assertEqual(settings.signal_export_root, Path("/tmp/signals"))
        self.assertEqual(settings.feature_wait_timeout("0910"), 900.0)

    def test_weekend_trade_semantics_for_20260810(self) -> None:
        calendar = TradingCalendar("XSHG")
        dates = resolve_live_dates(calendar, "2026-08-10", 2)
        self.assertEqual(dates.feature_date, pd.Timestamp("2026-08-07"))
        self.assertEqual(dates.label_cutoff, pd.Timestamp("2026-08-05"))
        self.assertEqual(dates.trade_date, pd.Timestamp("2026-08-10"))
        self.assertEqual(dates.expected_sell_date, pd.Timestamp("2026-08-11"))

    def test_end_date_uses_85_percent_but_history_uses_80_percent(self) -> None:
        sessions = pd.bdate_range("2026-01-01", periods=8)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "calendar.csv"
            pd.DataFrame({"date": sessions}).to_csv(path, index=False)
            calendar = TradingCalendar(local_path=path)
            feature_index = make_feature_index(sessions)
            returns = pd.DataFrame(
                1.0,
                index=sessions,
                columns=["%06d.SZ" % i for i in range(10)],
            )
            returns.loc[sessions[-1], returns.columns[:2]] = np.nan
            window = select_live_training_window(
                calendar,
                feature_index,
                returns,
                label_cutoff=sessions[-1],
                train_window_sessions=4,
                min_end_label_match_ratio=0.85,
                min_daily_label_match_ratio=0.80,
            )
            self.assertEqual(window.train_end, sessions[-2])
            self.assertEqual(window.label_staleness_sessions, 1)
            self.assertEqual(
                window.rejected_end_dates[0]["reason"],
                "label_match_ratio_below_threshold",
            )

    def test_historical_day_below_80_percent_stops(self) -> None:
        sessions = pd.bdate_range("2026-01-01", periods=8)
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "calendar.csv"
            pd.DataFrame({"date": sessions}).to_csv(path, index=False)
            calendar = TradingCalendar(local_path=path)
            feature_index = make_feature_index(sessions)
            returns = pd.DataFrame(
                1.0,
                index=sessions,
                columns=["%06d.SZ" % i for i in range(10)],
            )
            returns.loc[sessions[-3], returns.columns[:3]] = np.nan
            with self.assertRaisesRegex(ValueError, "below threshold"):
                select_live_training_window(
                    calendar,
                    feature_index,
                    returns,
                    label_cutoff=sessions[-1],
                    train_window_sessions=4,
                    min_end_label_match_ratio=0.85,
                    min_daily_label_match_ratio=0.80,
                )


class LiveEndToEndTests(unittest.TestCase):
    def test_small_run_publishes_trade_date_and_is_idempotent(self) -> None:
        rng = np.random.default_rng(42)
        sessions = pd.bdate_range("2026-01-05", periods=11)
        codes = ["%06d.SZ" % i for i in range(60)]
        index = pd.MultiIndex.from_product(
            [sessions[:-2], codes], names=["date", "stockcode"]
        )
        features = pd.DataFrame(
            rng.normal(size=(len(index), 3)).astype(np.float32),
            index=index,
            columns=["f1", "f2", "f3"],
        ).reset_index()
        raw = 0.5 * features["f1"] - 0.2 * features["f2"]
        returns = pd.Series(
            raw.to_numpy(),
            index=pd.MultiIndex.from_frame(features[["date", "stockcode"]]),
        ).unstack("stockcode")
        returns.columns = [column.split(".", 1)[0] for column in returns.columns]

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            feature_path = root / "features.parquet"
            label_path = root / "return_y.parquet"
            calendar_path = root / "calendar.csv"
            output_root = root / "output"
            features.to_parquet(feature_path, index=False)
            returns.to_parquet(label_path)
            pd.DataFrame({"date": sessions}).to_csv(calendar_path, index=False)
            settings = LiveSettings(
                feature_path=feature_path,
                return_y_path=label_path,
                output_root=output_root,
                signal_export_root=root / "signals",
                calendar_path=calendar_path,
                train_window_sessions=4,
                label_horizon_sessions=2,
                min_end_label_match_ratio=0.85,
                min_daily_label_match_ratio=0.80,
                expected_feature_count=3,
                source_stability_seconds=1.0,
                max_source_read_retries=1,
                seed=42,
                n_jobs=1,
                num_boost_round=5,
                early_stopping_rounds=2,
                save_joblib=False,
            )
            trade_date = sessions[-2]
            first = run_with_lock(
                settings, "0400", trade_date, check_only=False, no_wait=True
            )
            second = run_with_lock(
                settings, "0400", trade_date, check_only=False, no_wait=True
            )
            self.assertEqual(first, 0)
            self.assertEqual(second, 0)

            trade_root = output_root / ("trade_date=%s" % trade_date.strftime("%Y%m%d"))
            run_dirs = list((trade_root / "slot=0400").glob("run_id=*"))
            self.assertEqual(len(run_dirs), 1)
            signal = pd.read_parquet(run_dirs[0] / "signal.parquet")
            self.assertEqual(pd.Timestamp(signal.loc[0, "date"]), trade_date)
            self.assertEqual(len(signal.columns) - 1, len(codes))
            canonical = pd.read_csv(
                root / "signals" / ("%s_signal.csv" % trade_date.strftime("%Y%m%d"))
            )
            self.assertEqual(len(canonical), 1)
            self.assertEqual(len(canonical.columns) - 1, len(codes))
            with (run_dirs[0] / "manifest.json").open(encoding="utf-8") as handle:
                manifest = json.load(handle)
            self.assertEqual(manifest["dates"]["feature_date"], str(sessions[-3].date()))
            self.assertEqual(manifest["dates"]["trade_date"], str(trade_date.date()))
            self.assertEqual(manifest["training"]["train_days"], 4)
            self.assertEqual(
                manifest["semantics"]["expected_sell_date"],
                str(sessions[-1].date()),
            )

            final_run = run_with_lock(
                settings, "0910", trade_date, check_only=False, no_wait=True
            )
            self.assertEqual(final_run, 0)
            canonical_path = (
                root / "signals" / ("%s_signal.csv" % trade_date.strftime("%Y%m%d"))
            )
            final_mtime = canonical_path.stat().st_mtime_ns
            delayed_preliminary = run_with_lock(
                settings, "0400", trade_date, check_only=False, no_wait=True
            )
            self.assertEqual(delayed_preliminary, 0)
            self.assertEqual(canonical_path.stat().st_mtime_ns, final_mtime)


if __name__ == "__main__":
    unittest.main()
