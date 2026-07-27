from __future__ import annotations

import csv
import datetime as dt
import importlib
import json
import math
import os
import re
import shutil
import stat
import tempfile
from collections import defaultdict
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .core import SLOTS, percentile
from .curve import HISTORY_CSV, ROLL_SESSIONS, annualized_basis_rate, basis_rate, expiry_for_symbol
from .data import DEFAULT_OUTPUT_DIR
from .dynamic_selection import DYNAMIC_MINUTE_HISTORY_CSV, DYNAMIC_THRESHOLD_SCHEMA_VERSION, DYNAMIC_THRESHOLD_VERSION
from .monitor import load_env_file


BEIJING_TZ = dt.timezone(dt.timedelta(hours=8))
PROJECT_ROOT = Path(os.getenv("IH_BASIS_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
PROVIDER_CONFIG_PATH = PROJECT_ROOT / "ih_basis" / "config.env"
RAW_DIR_NAME = "minute_history_raw"
MINUTE_HISTORY_CSV = "ih_front_basis_minutes_3y.csv"
MINUTE_METADATA_JSON = "ih_minute_thresholds.json"
SCHEMA_VERSION = DYNAMIC_THRESHOLD_SCHEMA_VERSION
THRESHOLD_VERSION = "minute_1m_all_valid_v1"
THRESHOLD_SOURCE = "minute_1m_all_valid"
MIN_THRESHOLD_OBSERVATIONS = 10_000

OUTPUT_FIELDS = (
    "timestamp",
    "date",
    "symbol",
    "expiry",
    "dte",
    "spot_price",
    "futures_price",
    "futures_volume",
    "futures_open_interest",
    "basis_pct",
    "basis_percent",
    "annualized_basis_pct",
    "annualized_basis_percent",
    "spot_source",
    "futures_source",
)

DYNAMIC_OUTPUT_FIELDS = (
    "timestamp",
    "date",
    "symbol",
    "slot",
    "expiry",
    "dte",
    "spot_price",
    "futures_price",
    "futures_volume",
    "futures_open_interest",
    "basis_pct",
    "basis_percent",
    "annualized_basis_pct",
    "annualized_basis_percent",
    "spot_source",
    "futures_source",
)

TIMESTAMP_ALIASES = ("timestamp", "datetime", "date_time", "time", "日期时间", "时间")
CLOSE_ALIASES = ("close", "spot_close", "futures_close", "收盘", "收盘价", "最新价")
SYMBOL_ALIASES = ("symbol", "code", "contract", "合约", "合约代码", "证券代码")
VOLUME_ALIASES = ("volume", "vol", "成交量")
OPEN_INTEREST_ALIASES = ("open_interest", "position", "hold", "持仓量")


class MinuteHistoryError(RuntimeError):
    pass


def _atomic_write_json(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def _atomic_write_csv(rows: Sequence[dict], path: Path, fields: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w", newline="", encoding="utf-8-sig", delete=False, dir=path.parent, suffix=".tmp"
    ) as handle:
        temporary = Path(handle.name)
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


def _read_csv(path: Path) -> list[dict]:
    errors = []
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            with path.open("r", newline="", encoding=encoding) as handle:
                return list(csv.DictReader(handle))
        except UnicodeDecodeError as exc:
            errors.append(str(exc))
    raise MinuteHistoryError(f"Cannot decode CSV {path}: {'; '.join(errors)}")


def _field(row: dict, aliases: Sequence[str], required: bool = True) -> Optional[str]:
    lowered = {str(key).strip().lower(): value for key, value in row.items()}
    for alias in aliases:
        value = lowered.get(alias.lower())
        if value not in (None, ""):
            return str(value).strip()
    if required:
        raise MinuteHistoryError(f"Missing required column; accepted aliases: {', '.join(aliases)}")
    return None


def _parse_timestamp(value: str) -> dt.datetime:
    text = str(value).strip().replace("T", " ").replace("/", "-")
    if text.endswith("+08:00"):
        parsed = dt.datetime.fromisoformat(text)
    else:
        parsed = None
        for pattern in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y%m%d %H:%M:%S", "%Y%m%d %H:%M"):
            try:
                parsed = dt.datetime.strptime(text, pattern)
                break
            except ValueError:
                continue
        if parsed is None:
            parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=BEIJING_TZ)
    return parsed.astimezone(BEIJING_TZ).replace(second=0, microsecond=0)


def _normalise_symbol(value: str) -> str:
    text = str(value).upper().strip()
    match = re.search(r"IH\d{4}", text)
    if not match:
        raise MinuteHistoryError(f"Invalid IH contract symbol: {value}")
    return match.group(0)


def _is_valid_bar_end(timestamp: dt.datetime) -> bool:
    value = timestamp.time().replace(tzinfo=None)
    return dt.time(9, 31) <= value <= dt.time(11, 30) or dt.time(13, 1) <= value <= dt.time(15, 0)


def _normalise_rows(
    paths: Sequence[Path],
    kind: str,
    source: str,
    bar_time: str = "end",
) -> list[dict]:
    output = {}
    for path in paths:
        for raw in _read_csv(path):
            timestamp = _parse_timestamp(_field(raw, TIMESTAMP_ALIASES))
            if bar_time == "start":
                timestamp += dt.timedelta(minutes=1)
            if not _is_valid_bar_end(timestamp):
                continue
            close = float(_field(raw, CLOSE_ALIASES))
            if not math.isfinite(close) or close <= 0:
                continue
            row = {"timestamp": timestamp, "close": close, "source": source}
            if kind == "futures":
                symbol_text = _field(raw, SYMBOL_ALIASES, required=False) or path.stem
                row["symbol"] = _normalise_symbol(symbol_text)
                volume = _field(raw, VOLUME_ALIASES, required=False)
                open_interest = _field(raw, OPEN_INTEREST_ALIASES, required=False)
                row["volume"] = float(volume) if volume not in (None, "") else None
                row["open_interest"] = float(open_interest) if open_interest not in (None, "") else None
                key = (timestamp, row["symbol"])
            else:
                key = timestamp
            output[key] = row
    return [output[key] for key in sorted(output)]


def _month_sequence(start: dt.date, end: dt.date) -> list[tuple[int, int]]:
    year, month = start.year, start.month
    output = []
    while (year, month) <= (end.year, end.month):
        output.append((year, month))
        month += 1
        if month == 13:
            year += 1
            month = 1
    return output


def contract_symbols(start: dt.date, end: dt.date) -> list[str]:
    next_month = (end.replace(day=1) + dt.timedelta(days=32)).replace(day=1)
    return [f"IH{year % 100:02d}{month:02d}" for year, month in _month_sequence(start.replace(day=1), next_month)]


def _frame_rows(frame, symbol: Optional[str], source: str) -> list[dict]:
    if frame is None or getattr(frame, "empty", False):
        return []
    data = frame.reset_index()
    rows = []
    for raw in data.to_dict("records"):
        timestamp = None
        for key in ("time", "datetime", "index", "date"):
            if key in raw and raw[key] is not None:
                timestamp = raw[key]
                break
        if timestamp is None:
            timestamp = next((value for value in raw.values() if isinstance(value, (dt.datetime, dt.date))), None)
        if timestamp is None:
            continue
        item = {
            "timestamp": _parse_timestamp(str(timestamp)).isoformat(),
            "close": raw.get("close"),
            "open": raw.get("open"),
            "high": raw.get("high"),
            "low": raw.get("low"),
            "volume": raw.get("volume"),
            "open_interest": raw.get("open_interest"),
            "source": source,
        }
        if symbol:
            item["symbol"] = symbol
        if item["close"] not in (None, ""):
            rows.append(item)
    return rows


def _make_writable(path: Path) -> None:
    if path.exists():
        path.chmod(stat.S_IREAD | stat.S_IWRITE)


def _make_read_only(path: Path) -> None:
    path.chmod(stat.S_IREAD)


def _save_raw_rows(rows: Sequence[dict], path: Path, refresh: bool) -> None:
    if path.exists() and not refresh:
        return
    _make_writable(path)
    fields = ("timestamp", "symbol", "open", "high", "low", "close", "volume", "open_interest", "source")
    _atomic_write_csv(rows, path, fields)
    _make_read_only(path)


def _date_batches(start: dt.date, end: dt.date, days: int = 10) -> Iterable[tuple[dt.date, dt.date]]:
    cursor = start
    while cursor <= end:
        batch_end = min(end, cursor + dt.timedelta(days=days - 1))
        yield cursor, batch_end
        cursor = batch_end + dt.timedelta(days=1)


def _download_jqdata(start: dt.date, end: dt.date, raw_dir: Path, refresh: bool) -> dict:
    try:
        jq = importlib.import_module("jqdatasdk")
    except ImportError as exc:
        raise MinuteHistoryError("jqdatasdk is not installed; install it only after obtaining a JQData trial account") from exc
    load_env_file(PROVIDER_CONFIG_PATH)
    username, password = os.getenv("JQDATA_USERNAME"), os.getenv("JQDATA_PASSWORD")
    if not username or not password:
        raise MinuteHistoryError(f"JQDATA_USERNAME/JQDATA_PASSWORD are missing from {PROVIDER_CONFIG_PATH}")
    jq.auth(username, password)

    def get(code: str, fields: list[str]) -> list[dict]:
        collected = []
        for batch_start, batch_end in _date_batches(start, end):
            kwargs = dict(
                security=code,
                start_date=f"{batch_start.isoformat()} 09:30:00",
                end_date=f"{batch_end.isoformat()} 15:00:00",
                frequency="1m",
                fields=fields,
                skip_paused=False,
                fq=None,
            )
            try:
                frame = jq.get_price(panel=False, **kwargs)
            except TypeError:
                frame = jq.get_price(**kwargs)
            collected.extend(_frame_rows(frame, None, "jqdata"))
        return collected

    raw_dir.mkdir(parents=True, exist_ok=True)
    spot_path = raw_dir / "spot_000016.csv"
    if refresh or not spot_path.exists():
        _save_raw_rows(get("000016.XSHG", ["open", "high", "low", "close", "volume", "money"]), spot_path, True)
    downloaded = 1
    for symbol in contract_symbols(start, end):
        path = raw_dir / f"futures_{symbol}.csv"
        if path.exists() and not refresh:
            continue
        code = f"{symbol}.CCFX"
        rows = get(code, ["open", "high", "low", "close", "volume", "money", "open_interest"])
        for row in rows:
            row["symbol"] = symbol
        _save_raw_rows(rows, path, True)
        downloaded += 1
    return {"provider": "jqdata", "raw_dir": str(raw_dir), "files_downloaded": downloaded}


def _download_rqdata(start: dt.date, end: dt.date, raw_dir: Path, refresh: bool) -> dict:
    try:
        rq = importlib.import_module("rqdatac")
    except ImportError as exc:
        raise MinuteHistoryError("rqdatac is not installed; install it only after obtaining an RQData trial account") from exc
    load_env_file(PROVIDER_CONFIG_PATH)
    username, password = os.getenv("RQDATA_USERNAME"), os.getenv("RQDATA_PASSWORD")
    if username and password:
        rq.init(username, password)
    else:
        try:
            rq.init()
        except Exception as exc:
            raise MinuteHistoryError(f"RQData credentials or a local licence are required; configure {PROVIDER_CONFIG_PATH}") from exc

    def get(code: str, fields: list[str]) -> list[dict]:
        collected = []
        for batch_start, batch_end in _date_batches(start, end):
            frame = rq.get_price(
                code,
                start_date=batch_start,
                end_date=batch_end,
                frequency="1m",
                fields=fields,
                expect_df=True,
            )
            collected.extend(_frame_rows(frame, None, "rqdata"))
        return collected

    raw_dir.mkdir(parents=True, exist_ok=True)
    spot_path = raw_dir / "spot_000016.csv"
    if refresh or not spot_path.exists():
        _save_raw_rows(get("000016.XSHG", ["open", "high", "low", "close", "volume", "total_turnover"]), spot_path, True)
    downloaded = 1
    for symbol in contract_symbols(start, end):
        path = raw_dir / f"futures_{symbol}.csv"
        if path.exists() and not refresh:
            continue
        rows = get(symbol, ["open", "high", "low", "close", "volume", "open_interest"])
        for row in rows:
            row["symbol"] = symbol
        _save_raw_rows(rows, path, True)
        downloaded += 1
    return {"provider": "rqdata", "raw_dir": str(raw_dir), "files_downloaded": downloaded}


def download_provider(provider: str, start: dt.date, end: dt.date, raw_dir: Path, refresh: bool = False) -> dict:
    if provider == "jqdata":
        return _download_jqdata(start, end, raw_dir, refresh)
    if provider == "rqdata":
        return _download_rqdata(start, end, raw_dir, refresh)
    raise MinuteHistoryError(f"Unsupported download provider: {provider}")


def _copy_terminal_inputs(spot_file: Path, futures_path: Path, raw_dir: Path, refresh: bool) -> tuple[Path, list[Path]]:
    if not spot_file.exists():
        raise MinuteHistoryError(f"Spot CSV not found: {spot_file}")
    if not futures_path.exists():
        raise MinuteHistoryError(f"Futures CSV path not found: {futures_path}")
    raw_dir.mkdir(parents=True, exist_ok=True)
    spot_target = raw_dir / "spot_000016.csv"
    if refresh or not spot_target.exists():
        _make_writable(spot_target)
        shutil.copy2(spot_file, spot_target)
        _make_read_only(spot_target)
    source_files = [futures_path] if futures_path.is_file() else sorted(futures_path.rglob("*.csv"))
    targets = []
    for source in source_files:
        target = raw_dir / source.name
        if refresh or not target.exists():
            _make_writable(target)
            shutil.copy2(source, target)
            _make_read_only(target)
        targets.append(target)
    if not targets:
        raise MinuteHistoryError(f"No futures CSV files found under {futures_path}")
    return spot_target, targets


def _expiry_map(output_dir: Path) -> dict[str, dt.date]:
    path = output_dir / HISTORY_CSV
    if not path.exists():
        return {}
    result = {}
    for row in _read_csv(path):
        try:
            result[_normalise_symbol(row["symbol"])] = dt.date.fromisoformat(row["expiry"])
        except (KeyError, TypeError, ValueError, MinuteHistoryError):
            continue
    return result


def _select_symbols_by_date(futures: Sequence[dict], trading_dates: Sequence[dt.date], expiry_map: dict[str, dt.date]) -> dict[dt.date, str]:
    available = defaultdict(set)
    for row in futures:
        available[row["timestamp"].date()].add(row["symbol"])
    result = {}
    for date_value in trading_dates:
        contracts = sorted(
            (symbol for symbol in available.get(date_value, ()) if expiry_map.get(symbol, expiry_for_symbol(symbol)) >= date_value),
            key=lambda symbol: (expiry_map.get(symbol, expiry_for_symbol(symbol)), symbol),
        )
        if not contracts:
            continue
        selected = contracts[0]
        expiry = expiry_map.get(selected, expiry_for_symbol(selected))
        known = {item for item in trading_dates if date_value < item <= expiry}
        latest_known = max(trading_dates) if trading_dates else date_value
        cursor = max(date_value, latest_known) + dt.timedelta(days=1)
        while cursor <= expiry:
            if cursor.weekday() < 5:
                known.add(cursor)
            cursor += dt.timedelta(days=1)
        remaining = len(known)
        if remaining <= ROLL_SESSIONS and len(contracts) >= 2:
            selected = contracts[1]
        result[date_value] = selected
    return result


def build_continuous_minute_rows(
    spot_rows: Sequence[dict], futures_rows: Sequence[dict], output_dir: Path
) -> tuple[list[dict], dict]:
    spot = {row["timestamp"]: row for row in spot_rows}
    futures = {(row["timestamp"], row["symbol"]): row for row in futures_rows}
    trading_dates = sorted({timestamp.date() for timestamp in spot})
    expiry_map = _expiry_map(output_dir)
    selected = _select_symbols_by_date(futures_rows, trading_dates, expiry_map)
    output = []
    aligned_by_day = defaultdict(int)
    spot_by_day = defaultdict(int)
    for timestamp, spot_row in sorted(spot.items()):
        date_value = timestamp.date()
        spot_by_day[date_value] += 1
        symbol = selected.get(date_value)
        future = futures.get((timestamp, symbol)) if symbol else None
        if future is None:
            continue
        expiry = expiry_map.get(symbol, expiry_for_symbol(symbol))
        dte = (expiry - date_value).days
        rate = basis_rate(spot_row["close"], future["close"])
        annualized = annualized_basis_rate(rate, dte)
        if annualized is None or not math.isfinite(annualized):
            continue
        aligned_by_day[date_value] += 1
        output.append(
            {
                "timestamp": timestamp.isoformat(),
                "date": date_value.isoformat(),
                "symbol": symbol,
                "expiry": expiry.isoformat(),
                "dte": dte,
                "spot_price": spot_row["close"],
                "futures_price": future["close"],
                "futures_volume": future.get("volume"),
                "futures_open_interest": future.get("open_interest"),
                "basis_pct": rate,
                "basis_percent": rate * 100.0,
                "annualized_basis_pct": annualized,
                "annualized_basis_percent": annualized * 100.0,
                "spot_source": spot_row["source"],
                "futures_source": future["source"],
            }
        )
    diagnostics = {"spot_by_day": dict(spot_by_day), "aligned_by_day": dict(aligned_by_day)}
    return output, diagnostics


def build_dynamic_minute_rows(
    spot_rows: Sequence[dict], futures_rows: Sequence[dict], output_dir: Path
) -> tuple[list[dict], dict]:
    """Align every listed IH contract to 000016 without constructing a main series."""
    spot = {row["timestamp"]: row for row in spot_rows}
    expiry_map = _expiry_map(output_dir)
    symbols_by_day: dict[dt.date, set[str]] = defaultdict(set)
    futures_by_timestamp: dict[dt.datetime, list[dict]] = defaultdict(list)
    for row in futures_rows:
        date_value = row["timestamp"].date()
        expiry = expiry_map.get(row["symbol"], expiry_for_symbol(row["symbol"]))
        if expiry >= date_value:
            symbols_by_day[date_value].add(row["symbol"])
            futures_by_timestamp[row["timestamp"]].append(row)

    slots_by_day: dict[dt.date, dict[str, str]] = {}
    for date_value, symbols in symbols_by_day.items():
        ordered = sorted(symbols, key=lambda symbol: (expiry_map.get(symbol, expiry_for_symbol(symbol)), symbol))
        slots_by_day[date_value] = {symbol: SLOTS[index] for index, symbol in enumerate(ordered[: len(SLOTS)])}

    output = []
    spot_by_day = defaultdict(int)
    slot_minutes_by_day: dict[dt.date, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for timestamp, spot_row in sorted(spot.items()):
        date_value = timestamp.date()
        spot_by_day[date_value] += 1
        for future in futures_by_timestamp.get(timestamp, ()):
            symbol = future["symbol"]
            slot = slots_by_day.get(date_value, {}).get(symbol)
            if slot is None:
                continue
            try:
                open_interest = float(future.get("open_interest"))
            except (TypeError, ValueError):
                continue
            if not math.isfinite(open_interest) or open_interest <= 0:
                continue
            expiry = expiry_map.get(symbol, expiry_for_symbol(symbol))
            dte = (expiry - date_value).days
            rate = basis_rate(spot_row["close"], future["close"])
            annualized = annualized_basis_rate(rate, dte)
            if annualized is None or not math.isfinite(annualized):
                continue
            slot_minutes_by_day[date_value][slot] += 1
            output.append(
                {
                    "timestamp": timestamp.isoformat(),
                    "date": date_value.isoformat(),
                    "symbol": symbol,
                    "slot": slot,
                    "expiry": expiry.isoformat(),
                    "dte": dte,
                    "spot_price": spot_row["close"],
                    "futures_price": future["close"],
                    "futures_volume": future.get("volume"),
                    "futures_open_interest": open_interest,
                    "basis_pct": rate,
                    "basis_percent": rate * 100.0,
                    "annualized_basis_pct": annualized,
                    "annualized_basis_percent": annualized * 100.0,
                    "spot_source": spot_row["source"],
                    "futures_source": future["source"],
                }
            )
    diagnostics = {
        "spot_by_day": dict(spot_by_day),
        "slot_minutes_by_day": {date_value: dict(counts) for date_value, counts in slot_minutes_by_day.items()},
        "aligned_by_day": {
            date_value: min((slot_minutes_by_day[date_value].get(slot, 0) for slot in SLOTS[1:]), default=0)
            for date_value in spot_by_day
        },
    }
    return output, diagnostics


def _daily_reference(output_dir: Path) -> tuple[dict[dt.date, float], dict[tuple[dt.date, str], float]]:
    spot, futures = {}, {}
    path = output_dir / HISTORY_CSV
    if not path.exists():
        return spot, futures
    for row in _read_csv(path):
        try:
            date_value = dt.date.fromisoformat(row["date"])
            symbol = _normalise_symbol(row["symbol"])
            spot[date_value] = float(row["spot_close"])
            futures[(date_value, symbol)] = float(row["close"])
        except (KeyError, TypeError, ValueError, MinuteHistoryError):
            continue
    return spot, futures


def validate_minute_history(
    rows: Sequence[dict],
    diagnostics: dict,
    start: dt.date,
    end: dt.date,
    output_dir: Path,
    min_day_coverage: float = 0.99,
    min_bars_per_day: int = 230,
    min_crosschecks: int = 5,
) -> dict:
    dates = sorted(diagnostics["spot_by_day"])
    complete_dates = [date_value for date_value in dates if diagnostics["aligned_by_day"].get(date_value, 0) >= min_bars_per_day]
    day_coverage = len(complete_dates) / len(dates) if dates else 0.0
    row_keys = [(row["timestamp"], row.get("symbol")) for row in rows]
    duplicate_count = len(row_keys) - len(set(row_keys))
    within_bounds = bool(dates and dates[0] <= start + dt.timedelta(days=7) and dates[-1] >= end - dt.timedelta(days=7))

    daily_spot, daily_futures = _daily_reference(output_dir)
    last_by_day = {}
    for row in rows:
        last_by_day[(row["date"], row.get("symbol"))] = row
    spot_diffs, futures_diffs = [], []
    for row in last_by_day.values():
        date_value = dt.date.fromisoformat(row["date"])
        if date_value in daily_spot and row.get("spot_price") not in (None, ""):
            spot_diffs.append(abs(float(row["spot_price"]) - daily_spot[date_value]))
        key = (date_value, row.get("symbol"))
        if key in daily_futures and row.get("futures_price") not in (None, ""):
            futures_diffs.append(abs(float(row["futures_price"]) - daily_futures[key]))
    crosscheck_ok = (
        (min_crosschecks == 0 or (len(spot_diffs) >= min_crosschecks and len(futures_diffs) >= min_crosschecks))
        and (not spot_diffs or max(spot_diffs) <= 0.1)
        and (not futures_diffs or max(futures_diffs) <= 0.2)
    )
    accepted = bool(
        rows
        and duplicate_count == 0
        and within_bounds
        and day_coverage >= min_day_coverage
        and crosscheck_ok
        and len(rows) >= (MIN_THRESHOLD_OBSERVATIONS if min_bars_per_day >= 230 else 1)
    )
    return {
        "accepted": accepted,
        "requested_start": start.isoformat(),
        "requested_end": end.isoformat(),
        "actual_start": dates[0].isoformat() if dates else None,
        "actual_end": dates[-1].isoformat() if dates else None,
        "trading_days": len(dates),
        "complete_trading_days": len(complete_dates),
        "day_coverage": day_coverage,
        "minute_rows": len(rows),
        "duplicate_contract_minutes": duplicate_count,
        "duplicate_timestamps": duplicate_count,
        "date_bounds_ok": within_bounds,
        "spot_crosschecks": len(spot_diffs),
        "futures_crosschecks": len(futures_diffs),
        "max_spot_close_error": max(spot_diffs) if spot_diffs else None,
        "max_futures_close_error": max(futures_diffs) if futures_diffs else None,
        "crosscheck_ok": crosscheck_ok,
    }


def import_minute_history(
    provider: str,
    start: dt.date,
    end: dt.date,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    spot_file: Optional[Path] = None,
    futures_path: Optional[Path] = None,
    bar_time: str = "end",
    refresh: bool = False,
    allow_partial: bool = False,
) -> dict:
    if start > end:
        raise MinuteHistoryError("start must not be after end")
    raw_dir = output_dir / RAW_DIR_NAME / provider
    download = None
    if provider in ("jqdata", "rqdata"):
        download = download_provider(provider, start, end, raw_dir, refresh=refresh)
        spot_input = raw_dir / "spot_000016.csv"
        futures_inputs = sorted(raw_dir.glob("futures_*.csv"))
    elif provider == "csv":
        if spot_file is None or futures_path is None:
            raise MinuteHistoryError("CSV import requires --spot-file and --futures-path")
        spot_input, futures_inputs = _copy_terminal_inputs(spot_file, futures_path, raw_dir, refresh)
    else:
        raise MinuteHistoryError(f"Unsupported provider: {provider}")

    spot_rows = _normalise_rows([spot_input], "spot", provider, bar_time=bar_time)
    futures_rows = _normalise_rows(futures_inputs, "futures", provider, bar_time=bar_time)
    spot_rows = [row for row in spot_rows if start <= row["timestamp"].date() <= end]
    futures_rows = [row for row in futures_rows if start <= row["timestamp"].date() <= end]
    front_rows, _front_diagnostics = build_continuous_minute_rows(spot_rows, futures_rows, output_dir)
    rows, diagnostics = build_dynamic_minute_rows(spot_rows, futures_rows, output_dir)
    validation = validate_minute_history(
        rows,
        diagnostics,
        start,
        end,
        output_dir,
        min_day_coverage=0.0 if allow_partial else 0.99,
        min_bars_per_day=1 if allow_partial else 230,
        min_crosschecks=0 if allow_partial else 5,
    )
    # --allow-partial is for format checks only and must never activate production thresholds.
    if allow_partial:
        validation["accepted"] = False
        validation["partial_import"] = True

    _atomic_write_csv(front_rows, output_dir / MINUTE_HISTORY_CSV, OUTPUT_FIELDS)
    _atomic_write_csv(rows, output_dir / DYNAMIC_MINUTE_HISTORY_CSV, DYNAMIC_OUTPUT_FIELDS)
    values = [float(row["annualized_basis_pct"]) for row in rows]
    metadata = {
        "schema_version": SCHEMA_VERSION,
        "threshold_version": DYNAMIC_THRESHOLD_VERSION,
        "threshold_source": "minute_1m_dynamic_slot_month",
        "metric": "annualized_basis_pct",
        "method": "all_valid_contract_1m_bars_grouped_by_slot_and_calendar_month",
        "formula": "((spot-futures)/spot)*365/dte",
        "provider": provider,
        "generated_at": dt.datetime.now(BEIJING_TZ).isoformat(),
        "status": "accepted" if validation["accepted"] else "rejected",
        "validation": validation,
        "baseline_p5": percentile(values, 0.05) if values else None,
        "baseline_p95": percentile(values, 0.95) if values else None,
        "download": download,
        "outputs": {
            "dynamic_minutes_csv": DYNAMIC_MINUTE_HISTORY_CSV,
            "legacy_front_minutes_csv": MINUTE_HISTORY_CSV,
            "metadata_json": MINUTE_METADATA_JSON,
            "raw_dir": str(raw_dir),
        },
    }
    # Metadata is written last; runtime only switches after seeing accepted metadata.
    _atomic_write_json(metadata, output_dir / MINUTE_METADATA_JSON)
    return metadata


def load_minute_threshold_values(output_dir: Path, observation_date: dt.date) -> tuple[list[float], dict]:
    metadata_path = output_dir / MINUTE_METADATA_JSON
    history_path = output_dir / MINUTE_HISTORY_CSV
    if not metadata_path.exists() or not history_path.exists():
        raise MinuteHistoryError("validated historical minute data is not installed")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("schema_version") not in (1, SCHEMA_VERSION) or metadata.get("status") != "accepted":
        raise MinuteHistoryError("historical minute data has not passed acceptance")
    window_start = observation_date.replace(year=observation_date.year - 3)
    by_timestamp = {}
    for row in _read_csv(history_path):
        try:
            date_value = dt.date.fromisoformat(row["date"])
            value = float(row["annualized_basis_pct"])
            timestamp = _parse_timestamp(row["timestamp"]).isoformat()
        except (KeyError, TypeError, ValueError):
            continue
        if window_start <= date_value < observation_date and math.isfinite(value):
            by_timestamp[timestamp] = value

    live_path = output_dir / "ih_realtime_basis_minutes.csv"
    if live_path.exists():
        for row in _read_csv(live_path):
            try:
                date_value = dt.date.fromisoformat(row["date"])
                value = float(row["annualized_basis_pct"])
                timestamp = _parse_timestamp(row["quote_timestamp"]).isoformat()
            except (KeyError, TypeError, ValueError):
                continue
            if window_start <= date_value < observation_date and math.isfinite(value):
                by_timestamp.setdefault(timestamp, value)
    values = list(by_timestamp.values())
    if len(values) < MIN_THRESHOLD_OBSERVATIONS:
        raise MinuteHistoryError(f"only {len(values)} minute observations; need at least {MIN_THRESHOLD_OBSERVATIONS}")
    return values, metadata


def compute_minute_thresholds(output_dir: Path, observation_date: dt.date) -> tuple[float, float, int, dict]:
    values, metadata = load_minute_threshold_values(output_dir, observation_date)
    return percentile(values, 0.05), percentile(values, 0.95), len(values), metadata
