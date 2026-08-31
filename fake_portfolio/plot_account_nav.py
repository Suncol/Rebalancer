"""Plot closing account equity and normalized NAV from the daily account ledger."""

from __future__ import annotations

import argparse
import os
import tempfile
from pathlib import Path

os.environ.setdefault("MPLCONFIGDIR", "/tmp/trading-pipeline-matplotlib")

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import pandas as pd
import exchange_calendars as xcals
from matplotlib.ticker import FuncFormatter


DEFAULT_ACCOUNT_PATH = Path("fake_portfolio/data/daily_account.csv")
DEFAULT_OUTPUT_PATH = Path("fake_portfolio/data/account_equity_nav.png")
ACCOUNT_NAV_FILENAME = "account_equity_nav.png"


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Plot closing account equity and NAV from daily_account.csv."
    )
    parser.add_argument(
        "--account-path",
        type=Path,
        default=DEFAULT_ACCOUNT_PATH,
        help=f"Account ledger CSV (default: {DEFAULT_ACCOUNT_PATH}).",
    )
    parser.add_argument(
        "--output-path",
        type=Path,
        default=DEFAULT_OUTPUT_PATH,
        help=f"Output image path (default: {DEFAULT_OUTPUT_PATH}).",
    )
    return parser.parse_args()


def _load_account_series(account_path: Path) -> tuple[pd.DataFrame, float]:
    account = pd.read_csv(
        account_path,
        usecols=["trade_date", "opening_nav", "closing_nav"],
        dtype={"trade_date": "string"},
    )
    if account.empty:
        raise ValueError(f"account ledger is empty: {account_path}")

    account["trade_date"] = pd.to_datetime(
        account["trade_date"], format="%Y%m%d", errors="raise"
    )
    account = account.sort_values("trade_date", kind="stable").reset_index(drop=True)
    if account["trade_date"].duplicated().any():
        duplicates = account.loc[
            account["trade_date"].duplicated(keep=False), "trade_date"
        ]
        values = ", ".join(duplicates.dt.strftime("%Y%m%d").unique())
        raise ValueError(f"duplicate trade_date values in account ledger: {values}")
    if (account[["opening_nav", "closing_nav"]] <= 0).any().any():
        raise ValueError("opening_nav and closing_nav must be positive")

    nav_base = float(account.iloc[0]["opening_nav"])
    initial_date = xcals.get_calendar("XSHG").previous_session(
        account.iloc[0]["trade_date"]
    )
    initial_point = pd.DataFrame(
        {
            "trade_date": [initial_date],
            "opening_nav": [nav_base],
            "closing_nav": [nav_base],
        }
    )
    account = pd.concat([initial_point, account], ignore_index=True)
    account["normalized_nav"] = account["closing_nav"] / nav_base
    return account, nav_base


def _annotate_last_point(ax: plt.Axes, x: int, y: float, label: str) -> None:
    ax.annotate(
        label,
        xy=(x, y),
        xytext=(-8, 10),
        textcoords="offset points",
        ha="right",
        va="bottom",
        fontsize=9,
        fontweight="bold",
        color="#1f2937",
    )


def plot_account_nav(account: pd.DataFrame, nav_base: float, output_path: Path) -> None:
    plt.rcParams.update(
        {
            "axes.edgecolor": "#cbd5e1",
            "axes.labelcolor": "#475569",
            "axes.titlecolor": "#0f172a",
            "font.family": "DejaVu Sans",
            "font.size": 10,
            "xtick.color": "#64748b",
            "ytick.color": "#64748b",
        }
    )

    figure, (equity_ax, nav_ax) = plt.subplots(
        2,
        1,
        figsize=(12, 8),
        dpi=150,
        sharex=True,
        constrained_layout=True,
    )
    figure.patch.set_facecolor("#f8fafc")
    figure.suptitle(
        "Account Equity and Normalized NAV",
        x=0.06,
        ha="left",
        fontsize=18,
        fontweight="bold",
        color="#0f172a",
    )
    x_values = list(range(len(account)))

    for axis in (equity_ax, nav_ax):
        axis.set_facecolor("#ffffff")
        axis.grid(axis="y", color="#e2e8f0", linewidth=0.8)
        axis.spines[["top", "right"]].set_visible(False)
        axis.margins(x=0.08)

    equity_ax.plot(
        x_values,
        account["closing_nav"],
        color="#006d77",
        linewidth=2.4,
        marker="o",
        markersize=6,
        markeredgewidth=0,
    )
    equity_ax.fill_between(
        x_values,
        account["closing_nav"],
        account["closing_nav"].min() * 0.998,
        color="#83c5be",
        alpha=0.20,
    )
    equity_ax.set_title("Account Equity", loc="left", fontsize=12, pad=10)
    equity_ax.set_ylabel("CNY")
    equity_ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:,.0f}"))
    _annotate_last_point(
        equity_ax,
        x_values[-1],
        float(account.iloc[-1]["closing_nav"]),
        f"CNY {account.iloc[-1]['closing_nav']:,.2f}",
    )

    nav_ax.axhline(1.0, color="#94a3b8", linewidth=1, linestyle="--", label="Base 1.0")
    nav_ax.plot(
        x_values,
        account["normalized_nav"],
        color="#e76f51",
        linewidth=2.4,
        marker="o",
        markersize=6,
        markeredgewidth=0,
    )
    nav_ax.set_title(
        f"Normalized NAV (base: initial equity = CNY {nav_base:,.2f})",
        loc="left",
        fontsize=12,
        pad=10,
    )
    nav_ax.set_ylabel("NAV")
    nav_ax.set_xlabel("Trade Date")
    nav_ax.yaxis.set_major_formatter(FuncFormatter(lambda value, _: f"{value:.4f}"))
    nav_ax.legend(frameon=False, loc="upper left")
    _annotate_last_point(
        nav_ax,
        x_values[-1],
        float(account.iloc[-1]["normalized_nav"]),
        f"{account.iloc[-1]['normalized_nav']:.6f}",
    )

    tick_count = min(8, len(account))
    if tick_count == 1:
        tick_positions = [0]
    else:
        tick_positions = sorted(
            {
                round(index * (len(account) - 1) / (tick_count - 1))
                for index in range(tick_count)
            }
        )
    tick_labels = account.iloc[tick_positions]["trade_date"].dt.strftime("%Y-%m-%d")
    nav_ax.set_xticks(tick_positions, tick_labels, rotation=0)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{output_path.name}.tmp-", dir=output_path.parent
    )
    os.close(descriptor)
    temporary_path = Path(temporary_name)
    try:
        figure.savefig(
            temporary_path,
            format="png",
            bbox_inches="tight",
            facecolor=figure.get_facecolor(),
        )
        os.replace(temporary_path, output_path)
    finally:
        plt.close(figure)
        if temporary_path.exists():
            temporary_path.unlink()


def refresh_account_nav_chart(data_root: Path) -> Path:
    account_path = data_root / "daily_account.csv"
    output_path = data_root / ACCOUNT_NAV_FILENAME
    account, nav_base = _load_account_series(account_path)
    plot_account_nav(account, nav_base, output_path)
    return output_path


def main() -> None:
    args = _parse_args()
    account, nav_base = _load_account_series(args.account_path)
    plot_account_nav(account, nav_base, args.output_path)
    latest = account.iloc[-1]
    print(
        f"[done] output={args.output_path} rows={len(account)} "
        f"latest_date={latest['trade_date']:%Y%m%d} "
        f"closing_equity={latest['closing_nav']:.4f} "
        f"normalized_nav={latest['normalized_nav']:.8f}"
    )


if __name__ == "__main__":
    main()
