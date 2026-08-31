import tempfile
import unittest
import stat
from pathlib import Path
from types import SimpleNamespace

from fake_portfolio.recording import publish_record_copy, validate_record_copy


class FakePortfolioRecordingTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.data_root = self.root / "data"
        self.record_root = self.root / "record"
        self.day_root = self.data_root / "20260811"
        self.day_root.mkdir(parents=True)
        (self.day_root / "audit.json").write_text("{}\n", encoding="utf-8")
        (self.day_root / "final_positions.csv").write_text(
            "symbol,holding_number\n000001.SZ,100\n", encoding="utf-8"
        )
        (self.data_root / "daily_account.csv").write_text(
            "trade_date,closing_nav\n20260811,10000000\n", encoding="utf-8"
        )
        (self.data_root / "account_equity_nav.png").write_bytes(b"chart-day-1")
        self.config = SimpleNamespace(
            data_root=self.data_root,
            record_root=self.record_root,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_publish_copies_day_and_account_then_retries_idempotently(self) -> None:
        status, output = publish_record_copy(self.config, "20260811")

        self.assertEqual(status, "published")
        self.assertEqual(output, self.record_root / "20260811")
        self.assertEqual(
            (output / "final_positions.csv").read_bytes(),
            (self.day_root / "final_positions.csv").read_bytes(),
        )
        self.assertEqual(
            (self.record_root / "daily_account.csv").read_bytes(),
            (self.data_root / "daily_account.csv").read_bytes(),
        )
        self.assertEqual(
            (self.record_root / "account_equity_nav.png").read_bytes(),
            (self.data_root / "account_equity_nav.png").read_bytes(),
        )
        self.assertEqual(validate_record_copy(self.config, "20260811"), output)
        self.assertEqual(stat.S_IMODE(output.stat().st_mode), 0o755)
        self.assertEqual(
            stat.S_IMODE((output / "final_positions.csv").stat().st_mode), 0o644
        )
        self.assertEqual(
            stat.S_IMODE((self.record_root / "daily_account.csv").stat().st_mode),
            0o644,
        )
        self.assertEqual(
            stat.S_IMODE(
                (self.record_root / "account_equity_nav.png").stat().st_mode
            ),
            0o644,
        )

        retry_status, retry_output = publish_record_copy(self.config, "20260811")
        self.assertEqual(retry_status, "no_op_same_day")
        self.assertEqual(retry_output, output)

    def test_existing_day_with_different_content_is_not_overwritten(self) -> None:
        publish_record_copy(self.config, "20260811")
        recorded = self.record_root / "20260811" / "audit.json"
        recorded.write_text('{"changed": true}\n', encoding="utf-8")

        with self.assertRaisesRegex(FileExistsError, "content differs"):
            publish_record_copy(self.config, "20260811")

        self.assertEqual(recorded.read_text(encoding="utf-8"), '{"changed": true}\n')

    def test_daily_account_is_refreshed_after_a_later_day(self) -> None:
        publish_record_copy(self.config, "20260811")
        later_day = self.data_root / "20260812"
        later_day.mkdir()
        (later_day / "audit.json").write_text("{}\n", encoding="utf-8")
        (self.data_root / "daily_account.csv").write_text(
            "trade_date,closing_nav\n"
            "20260811,10000000\n"
            "20260812,10100000\n",
            encoding="utf-8",
        )
        (self.data_root / "account_equity_nav.png").write_bytes(b"chart-day-2")

        status, _ = publish_record_copy(self.config, "20260812")

        self.assertEqual(status, "published")
        self.assertEqual(
            (self.record_root / "daily_account.csv").read_bytes(),
            (self.data_root / "daily_account.csv").read_bytes(),
        )
        self.assertEqual(
            (self.record_root / "account_equity_nav.png").read_bytes(),
            (self.data_root / "account_equity_nav.png").read_bytes(),
        )
        validate_record_copy(self.config, "20260811")
        validate_record_copy(self.config, "20260812")

    def test_rejects_invalid_date_and_overlapping_roots(self) -> None:
        with self.assertRaisesRegex(ValueError, "YYYYMMDD"):
            publish_record_copy(self.config, "../20260811")

        overlapping = SimpleNamespace(
            data_root=self.data_root,
            record_root=self.data_root / "record",
        )
        with self.assertRaisesRegex(ValueError, "cannot contain"):
            publish_record_copy(overlapping, "20260811")


if __name__ == "__main__":
    unittest.main()
