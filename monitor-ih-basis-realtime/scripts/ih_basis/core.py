from __future__ import annotations

import bisect
import collections
import datetime as dt
import math
import random
import re
import statistics
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SLOTS = ("front", "next", "near_quarter", "far_quarter")
SLOT_ZH = {
    "front": "当月",
    "next": "下月",
    "near_quarter": "近季",
    "far_quarter": "远季",
    "other": "其他",
}
HORIZONS = (5, 20, 60, 120)


def percentile(values: Sequence[float], pct: float) -> float:
    clean = sorted(float(value) for value in values if value is not None and math.isfinite(float(value)))
    if not clean:
        raise ValueError("No finite values")
    if len(clean) == 1:
        return clean[0]
    pos = (len(clean) - 1) * pct
    lower = math.floor(pos)
    upper = math.ceil(pos)
    if lower == upper:
        return clean[lower]
    weight = pos - lower
    return clean[lower] * (1 - weight) + clean[upper] * weight


def percentile_rank(values: Sequence[float], value: float) -> Optional[float]:
    clean = sorted(float(item) for item in values if item is not None and math.isfinite(float(item)))
    if not clean or value is None or not math.isfinite(float(value)):
        return None
    left = bisect.bisect_left(clean, float(value))
    right = bisect.bisect_right(clean, float(value))
    return 100.0 * ((left + right) / 2.0) / len(clean)


def _parse_contract_month(symbol: str) -> Tuple[int, int]:
    match = re.fullmatch(r"IH(\d{2})(\d{2})", symbol.upper().strip())
    if not match:
        raise ValueError(f"Invalid IH contract: {symbol}")
    year = 2000 + int(match.group(1))
    month = int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid IH contract month: {symbol}")
    return year, month


def third_friday(year: int, month: int) -> dt.date:
    first = dt.date(year, month, 1)
    first_friday = first + dt.timedelta(days=(4 - first.weekday()) % 7)
    return first_friday + dt.timedelta(days=14)


def contract_expiry(
    symbol: str,
    observed_last_dates: Optional[Dict[str, dt.date]] = None,
    trading_dates: Optional[Sequence[dt.date]] = None,
) -> Tuple[dt.date, str]:
    if observed_last_dates and symbol in observed_last_dates:
        observed = observed_last_dates[symbol]
        latest_market_date = max(trading_dates) if trading_dates else None
        if latest_market_date is None or observed < latest_market_date:
            return observed, "observed"
    year, month = _parse_contract_month(symbol)
    expected = third_friday(year, month)
    if trading_dates:
        after = [date for date in trading_dates if date >= expected and date.month in (month, (month % 12) + 1)]
        if after:
            return after[0], "calendar_adjusted"
    return expected, "rule_estimated"


def classify_grade(rolling_pct: Optional[float]) -> str:
    if rolling_pct is None:
        return "样本不足"
    if rolling_pct >= 95:
        return "极端"
    if rolling_pct >= 90:
        return "大"
    if rolling_pct >= 75:
        return "较大"
    return "正常"


def _insert_sorted(values: List[float], value: float) -> None:
    bisect.insort(values, value)


def _remove_sorted(values: List[float], value: float) -> None:
    position = bisect.bisect_left(values, value)
    if position < len(values) and values[position] == value:
        values.pop(position)


def compute_basis_rows(
    futures_rows: Sequence[dict],
    spot_rows: Sequence[dict],
    rolling_sessions: int = 756,
    minimum_history: int = 252,
) -> List[dict]:
    spot_by_date = {row["date"]: row for row in spot_rows}
    trading_dates = sorted(spot_by_date)
    observed_last = {}
    for row in futures_rows:
        symbol = row["symbol"]
        observed_last[symbol] = max(observed_last.get(symbol, row["date"]), row["date"])

    prepared = []
    for row in futures_rows:
        spot = spot_by_date.get(row["date"])
        if not spot or float(row.get("close") or 0) <= 0 or float(spot.get("close") or 0) <= 0:
            continue
        expiry, expiry_source = contract_expiry(row["symbol"], observed_last, trading_dates)
        dte = (expiry - row["date"]).days
        if dte < 0:
            continue
        item = dict(row)
        item["spot_close"] = float(spot["close"])
        item["spot_source"] = spot.get("source", "unknown")
        item["expiry"] = expiry
        item["expiry_source"] = expiry_source
        item["dte"] = dte
        item["basis_points"] = item["spot_close"] - float(item["close"])
        item["basis_pct"] = item["basis_points"] / item["spot_close"]
        item["annualized_basis_pct"] = item["basis_pct"] * 365.0 / dte if dte >= 5 else None
        item["calendar_month"] = row["date"].month
        prepared.append(item)

    by_date: Dict[dt.date, List[dict]] = collections.defaultdict(list)
    for row in prepared:
        by_date[row["date"]].append(row)
    for rows in by_date.values():
        rows.sort(key=lambda item: (item["expiry"], item["symbol"]))
        for index, item in enumerate(rows):
            item["slot"] = SLOTS[index] if index < len(SLOTS) else "other"
            item["slot_zh"] = SLOT_ZH[item["slot"]]
        liquidity = sorted(
            rows,
            key=lambda item: (float(item.get("open_interest") or 0), float(item.get("volume") or 0)),
            reverse=True,
        )
        for rank, item in enumerate(liquidity, 1):
            item["liquidity_rank"] = rank

    histories: Dict[str, List[float]] = collections.defaultdict(list)
    rolling_sorted: Dict[str, List[float]] = collections.defaultdict(list)
    rolling_queue: Dict[str, collections.deque] = collections.defaultdict(collections.deque)
    seasonal_histories: Dict[Tuple[str, int], List[float]] = collections.defaultdict(list)

    result = []
    for date_value in sorted(by_date):
        for item in by_date[date_value]:
            value = item["annualized_basis_pct"]
            slot = item["slot"]
            seasonal_key = (slot, item["calendar_month"])
            if value is None:
                item.update(
                    expanding_percentile=None,
                    rolling_3y_percentile=None,
                    seasonal_percentile=None,
                    grade="临近交割",
                    signal=False,
                )
            else:
                prior = histories[slot]
                rolling_values = rolling_sorted[slot]
                seasonal = seasonal_histories[seasonal_key]
                expanding_pct = percentile_rank(prior, value) if len(prior) >= minimum_history else None
                rolling_pct = percentile_rank(rolling_values, value) if len(rolling_values) >= minimum_history else None
                seasonal_pct = percentile_rank(seasonal, value) if len(seasonal) >= 40 else None
                item["expanding_percentile"] = expanding_pct
                item["rolling_3y_percentile"] = rolling_pct
                item["seasonal_percentile"] = seasonal_pct
                item["grade"] = classify_grade(rolling_pct)
                item["signal"] = bool(
                    rolling_pct is not None
                    and expanding_pct is not None
                    and rolling_pct >= 90
                    and expanding_pct >= 75
                    and item["liquidity_rank"] <= 2
                    and item["dte"] >= 5
                )
                histories[slot].append(value)
                _insert_sorted(rolling_values, value)
                rolling_queue[slot].append(value)
                if len(rolling_queue[slot]) > rolling_sessions:
                    _remove_sorted(rolling_values, rolling_queue[slot].popleft())
                seasonal.append(value)
            result.append(item)
    return result


def summarize_thresholds(rows: Sequence[dict]) -> List[dict]:
    grouped: Dict[str, List[dict]] = collections.defaultdict(list)
    for row in rows:
        if row.get("annualized_basis_pct") is not None:
            grouped[row["slot"]].append(row)
    output = []
    for slot in SLOTS:
        items = grouped.get(slot, [])
        if not items:
            continue
        output.append(
            {
                "slot": slot,
                "slot_zh": SLOT_ZH[slot],
                "count": len(items),
                "basis_points_p75": percentile([row["basis_points"] for row in items], 0.75),
                "basis_points_p90": percentile([row["basis_points"] for row in items], 0.90),
                "basis_points_p95": percentile([row["basis_points"] for row in items], 0.95),
                "basis_pct_p75": percentile([row["basis_pct"] for row in items], 0.75),
                "basis_pct_p90": percentile([row["basis_pct"] for row in items], 0.90),
                "basis_pct_p95": percentile([row["basis_pct"] for row in items], 0.95),
                "annualized_p75": percentile([row["annualized_basis_pct"] for row in items], 0.75),
                "annualized_p90": percentile([row["annualized_basis_pct"] for row in items], 0.90),
                "annualized_p95": percentile([row["annualized_basis_pct"] for row in items], 0.95),
            }
        )
    return output


def summarize_seasonal_thresholds(rows: Sequence[dict]) -> List[dict]:
    grouped: Dict[Tuple[str, int], List[float]] = collections.defaultdict(list)
    for row in rows:
        value = row.get("annualized_basis_pct")
        if value is not None:
            grouped[(row["slot"], int(row["calendar_month"]))].append(value)
    output = []
    for slot in SLOTS:
        for month in range(1, 13):
            values = grouped.get((slot, month), [])
            if not values:
                continue
            output.append(
                {
                    "slot": slot,
                    "slot_zh": SLOT_ZH[slot],
                    "calendar_month": month,
                    "count": len(values),
                    "annualized_p75": percentile(values, 0.75),
                    "annualized_p90": percentile(values, 0.90),
                    "annualized_p95": percentile(values, 0.95),
                }
            )
    return output


def build_daily_signal_rows(rows: Sequence[dict]) -> List[dict]:
    by_date: Dict[dt.date, List[dict]] = collections.defaultdict(list)
    for row in rows:
        by_date[row["date"]].append(row)
    output = []
    for date_value in sorted(by_date):
        eligible = [row for row in by_date[date_value] if row.get("liquidity_rank", 99) <= 2 and row.get("dte", 0) >= 5]
        if not eligible:
            continue
        best = max(
            eligible,
            key=lambda row: (
                row.get("rolling_3y_percentile") if row.get("rolling_3y_percentile") is not None else -1,
                row.get("annualized_basis_pct") if row.get("annualized_basis_pct") is not None else -999,
            ),
        )
        output.append(best)
    return output


def _max_drawdown(values: Sequence[float]) -> Optional[float]:
    if not values:
        return None
    peak = values[0]
    worst = 0.0
    for value in values:
        peak = max(peak, value)
        if peak > 0:
            worst = min(worst, value / peak - 1.0)
    return worst


def _summary_stats(values: Sequence[float]) -> dict:
    clean = [float(value) for value in values if value is not None and math.isfinite(float(value))]
    if not clean:
        return {
            "count": 0,
            "mean": None,
            "median": None,
            "win_rate": None,
            "mean_ci95_low": None,
            "mean_ci95_high": None,
        }
    stats = {
        "count": len(clean),
        "mean": statistics.fmean(clean),
        "median": statistics.median(clean),
        "win_rate": sum(value > 0 for value in clean) / len(clean),
    }
    if len(clean) < 3:
        stats["mean_ci95_low"] = None
        stats["mean_ci95_high"] = None
        return stats
    rng = random.Random(905)
    means = []
    for _ in range(2000):
        sample = [clean[rng.randrange(len(clean))] for _ in range(len(clean))]
        means.append(statistics.fmean(sample))
    stats["mean_ci95_low"] = percentile(means, 0.025)
    stats["mean_ci95_high"] = percentile(means, 0.975)
    return stats


def direction_event_study(
    basis_rows: Sequence[dict], spot_rows: Sequence[dict], horizons: Sequence[int] = HORIZONS
) -> Tuple[List[dict], List[dict]]:
    signals = {row["date"]: row for row in build_daily_signal_rows(basis_rows)}
    dates = sorted(row["date"] for row in spot_rows)
    spot = {row["date"]: float(row["close"]) for row in spot_rows}
    index_by_date = {date_value: index for index, date_value in enumerate(dates)}
    event_dates = []
    last_signal_index = None
    for date_value in dates:
        row = signals.get(date_value)
        if not row or not row.get("signal"):
            continue
        current_index = index_by_date[date_value]
        if last_signal_index is None or current_index > last_signal_index + 1:
            event_dates.append(date_value)
        last_signal_index = current_index

    events = []
    for signal_date in event_dates:
        signal_index = index_by_date[signal_date]
        entry_index = signal_index + 1
        if entry_index >= len(dates):
            continue
        entry_date = dates[entry_index]
        signal_row = signals[signal_date]
        event = {
            "signal_date": signal_date,
            "entry_date": entry_date,
            "symbol": signal_row["symbol"],
            "slot": signal_row["slot"],
            "annualized_basis_pct": signal_row["annualized_basis_pct"],
            "rolling_3y_percentile": signal_row["rolling_3y_percentile"],
        }
        for horizon in horizons:
            exit_index = entry_index + horizon
            if exit_index >= len(dates):
                event[f"return_{horizon}d"] = None
                event[f"max_drawdown_{horizon}d"] = None
                continue
            path_dates = dates[entry_index : exit_index + 1]
            path = [spot[date_value] for date_value in path_dates]
            event[f"return_{horizon}d"] = path[-1] / path[0] - 1.0
            event[f"max_drawdown_{horizon}d"] = _max_drawdown(path)
        events.append(event)

    summary = []
    for horizon in horizons:
        signal_returns = [event[f"return_{horizon}d"] for event in events if event[f"return_{horizon}d"] is not None]
        unconditional = []
        for entry_index in range(1, max(1, len(dates) - horizon)):
            exit_index = entry_index + horizon
            if exit_index < len(dates):
                unconditional.append(spot[dates[exit_index]] / spot[dates[entry_index]] - 1.0)
        signal_stats = _summary_stats(signal_returns)
        baseline_stats = _summary_stats(unconditional)
        summary.append(
            {
                "horizon": horizon,
                **{f"signal_{key}": value for key, value in signal_stats.items()},
                **{f"baseline_{key}": value for key, value in baseline_stats.items()},
                "mean_excess_vs_baseline": (
                    signal_stats["mean"] - baseline_stats["mean"]
                    if signal_stats["mean"] is not None and baseline_stats["mean"] is not None
                    else None
                ),
            }
        )
    return events, summary


def basis_capture_study(
    basis_rows: Sequence[dict], spot_rows: Sequence[dict], cost_bps_per_side: Sequence[float] = (0, 1, 2)
) -> Tuple[List[dict], List[dict]]:
    spot_by_date = {row["date"]: float(row["close"]) for row in spot_rows}
    dates = sorted(spot_by_date)
    index_by_date = {date_value: index for index, date_value in enumerate(dates)}
    signal_rows = {row["date"]: row for row in build_daily_signal_rows(basis_rows) if row.get("signal")}
    by_symbol_date = {(row["symbol"], row["date"]): row for row in basis_rows}
    matured_symbols = {
        row["symbol"]
        for row in basis_rows
        if row.get("dte") is not None and row["dte"] < 5
    }

    episodes = []
    last_signal_index = None
    for signal_date in sorted(signal_rows):
        signal_index = index_by_date.get(signal_date)
        if signal_index is None:
            continue
        if last_signal_index is not None and signal_index <= last_signal_index + 1:
            last_signal_index = signal_index
            continue
        last_signal_index = signal_index
        entry_index = signal_index + 1
        if entry_index >= len(dates):
            continue
        entry_date = dates[entry_index]
        signal = signal_rows[signal_date]
        if signal["symbol"] not in matured_symbols:
            continue
        entry = by_symbol_date.get((signal["symbol"], entry_date))
        if not entry or entry.get("dte", 0) < 5:
            continue
        candidate_dates = [
            date_value
            for date_value in dates[entry_index:]
            if (signal["symbol"], date_value) in by_symbol_date
            and by_symbol_date[(signal["symbol"], date_value)].get("dte", -1) >= 5
        ]
        if len(candidate_dates) < 2:
            continue
        exit_date = candidate_dates[-1]
        exit_row = by_symbol_date[(signal["symbol"], exit_date)]
        futures_return = float(exit_row["close"]) / float(entry["close"]) - 1.0
        spot_return = spot_by_date[exit_date] / spot_by_date[entry_date] - 1.0
        event = {
            "signal_date": signal_date,
            "entry_date": entry_date,
            "exit_date": exit_date,
            "holding_trading_days": index_by_date[exit_date] - entry_index,
            "symbol": signal["symbol"],
            "slot": signal["slot"],
            "entry_annualized_basis_pct": signal["annualized_basis_pct"],
            "futures_return": futures_return,
            "spot_return": spot_return,
            "basis_excess_return_gross": futures_return - spot_return,
        }
        for cost in cost_bps_per_side:
            event[f"basis_excess_return_cost_{cost:g}bps"] = futures_return - spot_return - 2 * cost / 10000.0
        episodes.append(event)

    summary = []
    for cost in cost_bps_per_side:
        field = f"basis_excess_return_cost_{cost:g}bps"
        stats = _summary_stats([event[field] for event in episodes])
        summary.append({"cost_bps_per_side": cost, **stats})
    return episodes, summary


def latest_contracts(rows: Sequence[dict]) -> List[dict]:
    if not rows:
        return []
    latest_date = max(row["date"] for row in rows)
    return sorted(
        [row for row in rows if row["date"] == latest_date],
        key=lambda row: row["expiry"],
    )
