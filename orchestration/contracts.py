from __future__ import annotations

from dataclasses import dataclass
from datetime import time as wall_time
from types import MappingProxyType
from typing import Literal, Mapping, Optional


PortfolioStage = Literal["0930", "0936", "1035", "1310", "1405"]
TimingStage = Literal["0936", "1310"]
IntradayEvent = Literal[
    "signal", "0930", "0930_sync", "0936", "1035", "1310", "1405"
]

PORTFOLIO_STAGES: tuple[PortfolioStage, ...] = (
    "0930",
    "0936",
    "1035",
    "1310",
    "1405",
)
TIMING_STAGES: tuple[TimingStage, ...] = ("0936", "1310")


@dataclass(frozen=True)
class StageContract:
    stage: PortfolioStage
    required_completed: tuple[PortfolioStage, ...]
    execution_window: str
    price_mode: Optional[str]
    timing_stage: Optional[TimingStage] = None


STAGE_CONTRACTS: Mapping[PortfolioStage, StageContract] = MappingProxyType(
    {
        "0930": StageContract("0930", (), "0930_0936", "reference_close"),
        "0936": StageContract(
            "0936", ("0930",), "0936_1035", "current", "0936"
        ),
        "1035": StageContract(
            "1035", ("0930", "0936"), "1035_1130", None
        ),
        "1310": StageContract(
            "1310",
            ("0930", "0936", "1035"),
            "1310_1405",
            "current",
            "1310",
        ),
        "1405": StageContract(
            "1405",
            ("0930", "0936", "1035", "1310"),
            "1405_1455",
            None,
        ),
    }
)


@dataclass(frozen=True)
class AutomaticEventContract:
    event: IntradayEvent
    cron: str
    stage: Optional[PortfolioStage]
    sync_stage: bool
    run_stage: bool = True
    latest_automatic_start: Optional[wall_time] = None


AUTOMATIC_INTRADAY_EVENTS: Mapping[IntradayEvent, AutomaticEventContract] = (
    MappingProxyType(
        {
            "signal": AutomaticEventContract(
                "signal",
                "20 9 * * 1-5",
                None,
                False,
                latest_automatic_start=wall_time(9, 30),
            ),
            "0930": AutomaticEventContract(
                "0930",
                "25 9 * * 1-5",
                "0930",
                False,
                latest_automatic_start=wall_time(9, 30),
            ),
            "0930_sync": AutomaticEventContract(
                "0930_sync",
                "29 9 * * 1-5",
                "0930",
                True,
                run_stage=False,
                latest_automatic_start=wall_time(9, 30),
            ),
            # Prefect cron is minute-granular.  The timing task waits for the
            # fixed [09:34:30, 09:35:30) slice to be complete, while a delayed
            # run reads that same historical slice immediately.
            "0936": AutomaticEventContract(
                "0936",
                "34 9 * * 1-5",
                "0936",
                True,
                latest_automatic_start=wall_time(10, 35),
            ),
            "1035": AutomaticEventContract(
                "1035",
                "35 10 * * 1-5",
                "1035",
                True,
                latest_automatic_start=wall_time(11, 30),
            ),
            # Likewise, this run waits for [13:08:13, 13:09:13) only when the
            # fixed slice is not complete yet.
            "1310": AutomaticEventContract(
                "1310",
                "8 13 * * 1-5",
                "1310",
                True,
                latest_automatic_start=wall_time(14, 5),
            ),
            "1405": AutomaticEventContract(
                "1405",
                "4 14 * * 1-5",
                "1405",
                True,
                latest_automatic_start=wall_time(14, 55),
            ),
        }
    )
)


@dataclass(frozen=True)
class ScheduledDeployment:
    name: str
    flow_kind: Literal["intraday", "data_sync", "live_signal", "eod"]
    cron: str
    parameters: Mapping[str, str]


# These schedules reproduce the tracked cron contracts.  The application-level
# XSHG check remains authoritative, so daily data/model schedules are harmless
# no-ops on non-sessions.
SCHEDULED_DEPLOYMENTS: tuple[ScheduledDeployment, ...] = (
    ScheduledDeployment(
        "data-training-0350",
        "data_sync",
        "50 3 * * *",
        MappingProxyType({"job": "training"}),
    ),
    ScheduledDeployment(
        "feature-signal-0400",
        "live_signal",
        "0 4 * * *",
        MappingProxyType({"slot": "0400"}),
    ),
    ScheduledDeployment(
        "data-training-0900",
        "data_sync",
        "0 9 * * *",
        MappingProxyType({"job": "training"}),
    ),
    ScheduledDeployment(
        "data-market-timing-0900",
        "data_sync",
        "0 9 * * *",
        MappingProxyType({"job": "market_timing"}),
    ),
    ScheduledDeployment(
        "feature-signal-0910",
        "live_signal",
        "5 9 * * *",
        MappingProxyType({"slot": "0910"}),
    ),
    *tuple(
        ScheduledDeployment(
            "intraday-%s" % event,
            "intraday",
            contract.cron,
            MappingProxyType({"event": event}),
        )
        for event, contract in AUTOMATIC_INTRADAY_EVENTS.items()
    ),
    ScheduledDeployment(
        "data-noon-1300",
        "data_sync",
        "0 13 * * *",
        MappingProxyType({"job": "noon"}),
    ),
    ScheduledDeployment(
        "fake-portfolio-eod-2030",
        "eod",
        "30 20 * * 1-5",
        MappingProxyType({}),
    ),
)
