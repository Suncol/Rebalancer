"""Prefect orchestration for the trading pipeline.

The package deliberately contains no portfolio-allocation or Level-2 accounting
math.  It coordinates the existing application services and keeps automatic
and operator-initiated entry points separate.
"""

from .contracts import PORTFOLIO_STAGES, TIMING_STAGES

__all__ = ["PORTFOLIO_STAGES", "TIMING_STAGES"]

