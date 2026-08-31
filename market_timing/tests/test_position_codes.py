from __future__ import annotations

import io
import json
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from pathlib import Path

from market_timing.calculate_position_codes import main
from market_timing.position_codes import calculate_position_codes
from market_timing.run_manual_timing_position import _parser as manual_parser
from market_timing.run_timing_position import _parser as automatic_parser
from market_timing.timing_position import load_timing_config


class PositionCodeCalculationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config_path = Path(__file__).resolve().parents[1] / "ti_cofig"
        cls.config = load_timing_config(cls.config_path)

    def test_00_plus_10_is_afternoon_and_uses_production_multiplier(self) -> None:
        calculation = calculate_position_codes(self.config, "00+10")
        self.assertEqual(calculation.phase, "afternoon")
        self.assertEqual(calculation.result.stage, "1310")
        self.assertEqual(calculation.result.combined_state, "00+10")
        self.assertEqual(calculation.result.raw_position, Decimal("0.69"))
        self.assertEqual(calculation.result.multiplier, Decimal("0.9"))
        self.assertEqual(calculation.result.target_position, Decimal("0.621"))

    def test_reversed_code_order_is_next_morning_carry(self) -> None:
        calculation = calculate_position_codes(self.config, "10+00")
        self.assertEqual(calculation.phase, "morning")
        self.assertEqual(calculation.result.stage, "0936")
        self.assertEqual(calculation.result.combined_state, "10+00")
        self.assertEqual(calculation.result.target_position, Decimal("0.69"))
        self.assertEqual(calculation.result.multiplier, Decimal(1))

    def test_all_valid_afternoon_pairs_use_shared_position_math(self) -> None:
        expected = {
            "00+10": "0.621",
            "00+11": "0.801",
            "01+10": "0.720",
            "01+11": "0.900",
        }
        for expression, target in expected.items():
            with self.subTest(expression=expression):
                result = calculate_position_codes(self.config, expression).result
                self.assertEqual(result.target_position, Decimal(target))

    def test_explicit_phase_resolves_ambiguous_single_component(self) -> None:
        afternoon = calculate_position_codes(
            self.config, "00", phase="afternoon"
        )
        self.assertEqual(afternoon.result.target_position, Decimal("0.396"))
        morning = calculate_position_codes(self.config, "10", phase="morning")
        self.assertEqual(morning.result.target_position, Decimal("0.25"))

    def test_invalid_expressions_are_rejected(self) -> None:
        for expression in ("", "00+01", "10+11", "00+10+11", "XX"):
            with self.subTest(expression=expression):
                with self.assertRaises(ValueError):
                    calculate_position_codes(self.config, expression)

    def test_cli_is_read_only_json_output(self) -> None:
        output = io.StringIO()
        with redirect_stdout(output):
            exit_code = main(
                ["00+10", "--timing-config", str(self.config_path), "--json"]
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["target_position"], "0.621")
        self.assertEqual(payload["combined_state"], "00+10")

    def test_manual_override_and_automatic_mdl_cli_are_separate(self) -> None:
        automatic_options = {action.dest for action in automatic_parser()._actions}
        manual_options = {action.dest for action in manual_parser()._actions}
        self.assertNotIn("signal_code", automatic_options)
        self.assertNotIn("reason", automatic_options)
        self.assertIn("signal_code", manual_options)
        self.assertIn("reason", manual_options)


if __name__ == "__main__":
    unittest.main()
