from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping, Tuple


@dataclass(frozen=True)
class TradingUnitPolicy:
    """Board-aware minimum positions and order quantities.

    Targets stay on a configurable share step. STAR Market orders and non-zero
    positions require at least 200 shares; ordinary A-share names require 100.
    """

    quantity_step_shares: int = 100
    default_minimum_shares: int = 100
    star_market_minimum_shares: int = 200
    star_market_prefixes: Tuple[str, ...] = ("688", "689")

    def __post_init__(self) -> None:
        values = (
            self.quantity_step_shares,
            self.default_minimum_shares,
            self.star_market_minimum_shares,
        )
        if any(int(value) <= 0 for value in values):
            raise ValueError("trading-unit share counts must be positive")
        if self.default_minimum_shares % self.quantity_step_shares:
            raise ValueError("default minimum must align to quantity step")
        if self.star_market_minimum_shares % self.quantity_step_shares:
            raise ValueError("STAR Market minimum must align to quantity step")
        if not self.star_market_prefixes:
            raise ValueError("STAR Market prefixes cannot be empty")

    def is_star_market(self, symbol: str) -> bool:
        normalized = str(symbol).strip().upper()
        code, separator, exchange = normalized.partition(".")
        return bool(
            separator
            and exchange == "SH"
            and any(code.startswith(prefix) for prefix in self.star_market_prefixes)
        )

    def minimum_position(self, symbol: str) -> int:
        if self.is_star_market(symbol):
            return self.star_market_minimum_shares
        return self.default_minimum_shares

    def minimum_order(self, symbol: str) -> int:
        return self.minimum_position(symbol)

    def is_valid_position(self, symbol: str, quantity: int) -> bool:
        quantity = int(quantity)
        return bool(
            quantity == 0
            or (
                quantity >= self.minimum_position(symbol)
                and quantity % self.quantity_step_shares == 0
            )
        )

    def is_valid_order(self, symbol: str, quantity: int) -> bool:
        quantity = int(quantity)
        return bool(
            quantity == 0
            or (
                quantity >= self.minimum_order(symbol)
                and quantity % self.quantity_step_shares == 0
            )
        )

    def floor_buy_quantity(self, symbol: str, share_room: int) -> int:
        step = self.quantity_step_shares
        quantity = max(0, int(share_room) // step * step)
        return quantity if quantity >= self.minimum_order(symbol) else 0

    def smallest_legal_sale(
        self, symbol: str, holding: int, minimum_quantity: int
    ) -> int:
        holding = int(holding)
        step = self.quantity_step_shares
        start = max(
            self.minimum_order(symbol),
            (int(minimum_quantity) + step - 1) // step * step,
        )
        for quantity in range(start, holding + 1, step):
            remaining = holding - quantity
            if self.is_valid_position(symbol, remaining):
                return quantity
        return 0

    def largest_legal_sale(
        self, symbol: str, holding: int, maximum_quantity: int
    ) -> int:
        holding = int(holding)
        step = self.quantity_step_shares
        maximum = min(holding, int(maximum_quantity)) // step * step
        for quantity in range(maximum, 0, -step):
            remaining = holding - quantity
            if self.is_valid_order(symbol, quantity) and self.is_valid_position(
                symbol, remaining
            ):
                return quantity
        return 0


def policy_from_config(config: Mapping[str, object]) -> TradingUnitPolicy:
    section = config.get("trading_units", {})
    if not isinstance(section, Mapping):
        raise ValueError("config.trading_units must be an object")
    prefixes: Iterable[object] = section.get(
        "star_market_prefixes", ("688", "689")
    )
    if isinstance(prefixes, (str, bytes)):
        raise ValueError("config.trading_units.star_market_prefixes must be a list")
    return TradingUnitPolicy(
        quantity_step_shares=int(section.get("quantity_step_shares", 100)),
        default_minimum_shares=int(section.get("default_minimum_shares", 100)),
        star_market_minimum_shares=int(
            section.get("star_market_minimum_shares", 200)
        ),
        star_market_prefixes=tuple(str(value) for value in prefixes),
    )
