from __future__ import annotations

import collections
import calendar
import csv
import datetime as dt
import json
import math
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Optional, Sequence

from .core import percentile, third_friday
from .data import DEFAULT_OUTPUT_DIR, _decode, _http_get


BEIJING_TZ = dt.timezone(dt.timedelta(hours=8))
LIVE_QUOTE_URL = "http://hq.sinajs.cn/list=nf_{symbol},sh000016"
CURVE_CSV = "ih_front_basis_3y.csv"
CURVE_PNG = "ih_front_basis_3y.png"
CURVE_3M_PNG = "ih_front_basis_3m.png"
LATEST_JSON = "ih_front_basis_latest.json"
ALERT_STATE_JSON = "ih_front_basis_alert_state.json"
HISTORY_CSV = "ih_basis_history.csv"
ROLL_SESSIONS = 5
MIN_ANNUALIZED_DTE = 5
ALERT_SCHEMA_VERSION = 2
ALERT_METRIC = "annualized_basis_pct"

CURVE_FIELDS = (
    "date",
    "symbol",
    "expiry",
    "dte",
    "spot_price",
    "futures_price",
    "basis_pct",
    "basis_percent",
    "annualized_basis_pct",
    "annualized_basis_percent",
    "session",
    "is_provisional",
    "roll",
    "quote_timestamp",
    "spot_quote_timestamp",
    "futures_quote_timestamp",
    "spot_source",
    "futures_source",
)


def basis_rate(spot_price: float, futures_price: float) -> float:
    spot = float(spot_price)
    futures = float(futures_price)
    if spot <= 0 or futures <= 0:
        raise ValueError("Spot and futures prices must be positive")
    return (spot - futures) / spot


def annualized_basis_rate(rate: float, dte: int) -> Optional[float]:
    days = int(dte)
    if days < MIN_ANNUALIZED_DTE:
        return None
    return float(rate) * 365.0 / days


def _parse_date(value: object) -> dt.date:
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, dt.date):
        return value
    return dt.datetime.strptime(str(value), "%Y-%m-%d").date()


def _parse_bool(value: object) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "y")


def _subtract_years(value: dt.date, years: int) -> dt.date:
    try:
        return value.replace(year=value.year - years)
    except ValueError:
        return value.replace(year=value.year - years, day=28)


def _subtract_months(value: dt.date, months: int) -> dt.date:
    total = value.year * 12 + value.month - 1 - months
    year, month = total // 12, total % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return dt.date(year, month, day)


def _add_months(year: int, month: int, count: int = 1) -> tuple[int, int]:
    total = year * 12 + month - 1 + count
    return total // 12, total % 12 + 1


def _weekday_sessions_after(date_value: dt.date, expiry: dt.date) -> int:
    count = 0
    cursor = date_value + dt.timedelta(days=1)
    while cursor <= expiry:
        if cursor.weekday() < 5:
            count += 1
        cursor += dt.timedelta(days=1)
    return count


def select_live_symbol(date_value: dt.date, roll_sessions: int = ROLL_SESSIONS) -> str:
    year, month = date_value.year, date_value.month
    expiry = third_friday(year, month)
    if date_value > expiry:
        year, month = _add_months(year, month)
        expiry = third_friday(year, month)
    if _weekday_sessions_after(date_value, expiry) <= roll_sessions:
        year, month = _add_months(year, month)
    return f"IH{year % 100:02d}{month:02d}"


def expiry_for_symbol(symbol: str) -> dt.date:
    match = re.fullmatch(r"IH(\d{2})(\d{2})", symbol.upper().strip())
    if not match:
        raise ValueError(f"Invalid IH contract: {symbol}")
    year, month = 2000 + int(match.group(1)), int(match.group(2))
    if not 1 <= month <= 12:
        raise ValueError(f"Invalid IH contract month: {symbol}")
    return third_friday(year, month)


def _remaining_sessions(
    date_value: dt.date,
    expiry: dt.date,
    trading_dates: Sequence[dt.date],
) -> int:
    known = {item for item in trading_dates if date_value < item <= expiry}
    latest_known = max(trading_dates) if trading_dates else date_value
    cursor = max(date_value, latest_known) + dt.timedelta(days=1)
    while cursor <= expiry:
        if cursor.weekday() < 5:
            known.add(cursor)
        cursor += dt.timedelta(days=1)
    return len(known)


def _history_row_to_curve(row: dict, roll: bool) -> dict:
    date_value = _parse_date(row["date"])
    expiry = _parse_date(row["expiry"])
    dte = (expiry - date_value).days
    spot = float(row["spot_close"])
    futures = float(row["close"])
    rate = basis_rate(spot, futures)
    annualized = annualized_basis_rate(rate, dte)
    return {
        "date": date_value,
        "symbol": row["symbol"],
        "expiry": expiry,
        "dte": dte,
        "spot_price": spot,
        "futures_price": futures,
        "basis_pct": rate,
        "basis_percent": rate * 100.0,
        "annualized_basis_pct": annualized,
        "annualized_basis_percent": annualized * 100.0 if annualized is not None else None,
        "session": "close",
        "is_provisional": False,
        "roll": roll,
        "quote_timestamp": "",
        "spot_quote_timestamp": "",
        "futures_quote_timestamp": "",
        "spot_source": row.get("spot_source") or "historical_spot_close",
        "futures_source": row.get("source") or "historical_futures_close",
    }


def build_continuous_rows(basis_rows: Sequence[dict], roll_sessions: int = ROLL_SESSIONS) -> list[dict]:
    by_date: dict[dt.date, list[dict]] = collections.defaultdict(list)
    for raw in basis_rows:
        row = dict(raw)
        row["date"] = _parse_date(row["date"])
        row["expiry"] = _parse_date(row["expiry"])
        if row["expiry"] >= row["date"]:
            by_date[row["date"]].append(row)
    trading_dates = sorted(by_date)
    output: list[dict] = []
    previous_symbol: Optional[str] = None
    for date_value in trading_dates:
        contracts = sorted(by_date[date_value], key=lambda item: (item["expiry"], item["symbol"]))
        if not contracts:
            continue
        selected = contracts[0]
        remaining = _remaining_sessions(date_value, selected["expiry"], trading_dates)
        if remaining <= roll_sessions and len(contracts) >= 2:
            selected = contracts[1]
        roll = previous_symbol is not None and selected["symbol"] != previous_symbol
        output.append(_history_row_to_curve(selected, roll=roll))
        previous_symbol = selected["symbol"]
    return output


def load_basis_history(path: Path) -> list[dict]:
    if not path.exists():
        raise FileNotFoundError(f"IH history file not found: {path}")
    output = []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            if not row.get("date") or not row.get("expiry") or not row.get("close") or not row.get("spot_close"):
                continue
            output.append(row)
    if not output:
        raise RuntimeError(f"No usable IH history rows in {path}")
    return output


def load_existing_final_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    output = []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            if _parse_bool(raw.get("is_provisional")):
                continue
            try:
                row = dict(raw)
                row["date"] = _parse_date(row["date"])
                row["expiry"] = _parse_date(row["expiry"]) if row.get("expiry") else expiry_for_symbol(row["symbol"])
                row["dte"] = int(row["dte"]) if row.get("dte") not in (None, "") else (row["expiry"] - row["date"]).days
                for key in ("spot_price", "futures_price", "basis_pct", "basis_percent"):
                    row[key] = float(row[key])
                annualized = annualized_basis_rate(row["basis_pct"], row["dte"])
                row["annualized_basis_pct"] = (
                    float(row["annualized_basis_pct"])
                    if row.get("annualized_basis_pct") not in (None, "")
                    else annualized
                )
                row["annualized_basis_percent"] = (
                    float(row["annualized_basis_percent"])
                    if row.get("annualized_basis_percent") not in (None, "")
                    else annualized * 100.0 if annualized is not None else None
                )
                row["is_provisional"] = False
                row["roll"] = _parse_bool(row.get("roll"))
                output.append(row)
            except (KeyError, TypeError, ValueError):
                continue
    return output


def merge_final_rows(base_rows: Sequence[dict], existing_rows: Sequence[dict]) -> list[dict]:
    merged = {row["date"]: dict(row) for row in base_rows}
    base_max = max(merged) if merged else None
    for row in existing_rows:
        if base_max is None or row["date"] > base_max:
            merged[row["date"]] = dict(row)
    output = [merged[key] for key in sorted(merged)]
    previous_symbol = None
    for row in output:
        row["roll"] = bool(previous_symbol is not None and row["symbol"] != previous_symbol)
        previous_symbol = row["symbol"]
    return output


def parse_live_payload(payload: str, symbol: str) -> dict:
    futures_match = re.search(rf'var hq_str_nf_{re.escape(symbol)}="([^"]*)";', payload)
    spot_match = re.search(r'var hq_str_sh000016="([^"]*)";', payload)
    if not futures_match or not spot_match:
        raise RuntimeError("Sina live response is missing IH or SSE 50 quote")
    futures_fields = futures_match.group(1).split(",")
    spot_fields = spot_match.group(1).split(",")
    if len(futures_fields) < 38 or len(spot_fields) < 32:
        raise RuntimeError("Sina live response has an unexpected field layout")
    try:
        futures_price = float(futures_fields[3])
        spot_price = float(spot_fields[3])
        futures_date = _parse_date(futures_fields[36])
        spot_date = _parse_date(spot_fields[30])
        futures_time = dt.time.fromisoformat(futures_fields[37])
        spot_time = dt.time.fromisoformat(spot_fields[31])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"Invalid Sina live quote fields: {exc}") from exc
    if futures_price <= 0 or spot_price <= 0:
        raise RuntimeError("Sina live quote contains a non-positive price")
    if futures_date != spot_date:
        raise RuntimeError(f"IH/SSE 50 quote dates differ: {futures_date} vs {spot_date}")
    return {
        "date": futures_date,
        "symbol": symbol,
        "futures_price": futures_price,
        "spot_price": spot_price,
        "futures_time": futures_time,
        "spot_time": spot_time,
        "futures_quote_timestamp": f"{futures_date.isoformat()}T{futures_time.isoformat()}",
        "spot_quote_timestamp": f"{spot_date.isoformat()}T{spot_time.isoformat()}",
        "futures_source": "sina_live_nf_contract",
        "spot_source": "sina_live_sh000016",
    }


def _minimum_session_time(session: str) -> dt.time:
    return dt.time(11, 30) if session == "midday" else dt.time(15, 0)


def fetch_live_pair(symbol: str, session: str, attempts: int = 3, retry_seconds: float = 20.0) -> dict:
    minimum_time = _minimum_session_time(session)
    last_error: Optional[Exception] = None
    for attempt in range(attempts):
        try:
            raw = _http_get(LIVE_QUOTE_URL.format(symbol=symbol), timeout=20, attempts=2)
            quote = parse_live_payload(_decode(raw), symbol)
            if quote["futures_time"] < minimum_time or quote["spot_time"] < minimum_time:
                raise RuntimeError(
                    f"Live quote is not fresh enough for {session}: "
                    f"IH {quote['futures_time']}, SSE50 {quote['spot_time']}"
                )
            return quote
        except Exception as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(retry_seconds)
    raise RuntimeError(f"Unable to obtain a fresh IH/SSE 50 live pair: {last_error}") from last_error


def make_live_curve_row(quote: dict, session: str, previous_symbol: Optional[str]) -> dict:
    date_value = _parse_date(quote["date"])
    expiry = expiry_for_symbol(quote["symbol"])
    dte = (expiry - date_value).days
    rate = basis_rate(quote["spot_price"], quote["futures_price"])
    annualized = annualized_basis_rate(rate, dte)
    latest_timestamp = max(quote["spot_quote_timestamp"], quote["futures_quote_timestamp"])
    return {
        "date": date_value,
        "symbol": quote["symbol"],
        "expiry": expiry,
        "dte": dte,
        "spot_price": float(quote["spot_price"]),
        "futures_price": float(quote["futures_price"]),
        "basis_pct": rate,
        "basis_percent": rate * 100.0,
        "annualized_basis_pct": annualized,
        "annualized_basis_percent": annualized * 100.0 if annualized is not None else None,
        "session": session,
        "is_provisional": session == "midday",
        "roll": bool(previous_symbol and previous_symbol != quote["symbol"]),
        "quote_timestamp": latest_timestamp,
        "spot_quote_timestamp": quote["spot_quote_timestamp"],
        "futures_quote_timestamp": quote["futures_quote_timestamp"],
        "spot_source": quote["spot_source"],
        "futures_source": quote["futures_source"],
    }


def upsert_live_row(rows: Sequence[dict], live_row: dict) -> list[dict]:
    by_date = {row["date"]: dict(row) for row in rows}
    current = by_date.get(live_row["date"])
    session_rank = {"midday": 1, "close": 2}
    if current is None or session_rank.get(live_row["session"], 0) >= session_rank.get(current.get("session"), 0):
        by_date[live_row["date"]] = dict(live_row)
    output = [by_date[key] for key in sorted(by_date)]
    previous_symbol = None
    for row in output:
        row["roll"] = bool(previous_symbol is not None and row["symbol"] != previous_symbol)
        previous_symbol = row["symbol"]
    return output


def trim_three_years(rows: Sequence[dict]) -> list[dict]:
    if not rows:
        return []
    latest_date = max(row["date"] for row in rows)
    start = _subtract_years(latest_date, 3)
    return [dict(row) for row in rows if start <= row["date"] <= latest_date]


def trim_months(rows: Sequence[dict], months: int = 3) -> list[dict]:
    if not rows:
        return []
    latest_date = max(row["date"] for row in rows)
    start = _subtract_months(latest_date, months)
    return [dict(row) for row in rows if start <= row["date"] <= latest_date]


def compute_prior_thresholds(rows: Sequence[dict], observation_date: dt.date) -> tuple[float, float, int]:
    start = _subtract_years(observation_date, 3)
    values = [
        float(row["annualized_basis_pct"])
        for row in rows
        if start <= row["date"] < observation_date
        and not _parse_bool(row.get("is_provisional"))
        and row.get("annualized_basis_pct") is not None
    ]
    if len(values) < 20:
        raise RuntimeError(f"Only {len(values)} finalized observations are available for P5/P95")
    return percentile(values, 0.05), percentile(values, 0.95), len(values)


def classify_extreme(value: float, p5: float, p95: float) -> str:
    if value >= p95:
        return "extreme_discount"
    if value <= p5:
        return "extreme_premium"
    return "normal"


def update_alert_state(state: dict, latest: dict, extreme: str) -> tuple[dict, bool]:
    session_rank = {"midday": 1, "close": 2}
    date_text = latest["date"].isoformat()
    session = latest.get("session") or "close"
    migrated = state.get("schema_version") != ALERT_SCHEMA_VERSION or state.get("metric") != ALERT_METRIC
    if migrated:
        state = {"active_extreme": "normal"}
    last_date = state.get("last_evaluated_date")
    last_session = state.get("last_evaluated_session")
    is_new = migrated or last_date is None or date_text > last_date or (
        date_text == last_date and session_rank.get(session, 0) > session_rank.get(last_session, 0)
    )
    if not is_new:
        return dict(state), False
    previous = state.get("active_extreme", "normal")
    notify = extreme != "normal" and extreme != previous
    updated = dict(state)
    updated.update(
        {
            "active_extreme": extreme,
            "schema_version": ALERT_SCHEMA_VERSION,
            "metric": ALERT_METRIC,
            "last_evaluated_date": date_text,
            "last_evaluated_session": session,
            "last_value": float(latest["annualized_basis_pct"]),
        }
    )
    if notify:
        updated["last_notified_direction"] = extreme
        updated["last_notified_date"] = date_text
        updated["last_notified_session"] = session
    return updated, notify


def _font(size: int, bold: bool = False):
    from PIL import ImageFont

    candidates = (
        Path("C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
    )
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _dashed_line(draw, coordinates, fill, width: int = 2, dash: int = 12, gap: int = 8) -> None:
    x0, y0, x1, y1 = coordinates
    if abs(y1 - y0) < 1e-9:
        cursor = x0
        while cursor < x1:
            draw.line((cursor, y0, min(cursor + dash, x1), y1), fill=fill, width=width)
            cursor += dash + gap
    else:
        cursor = y0
        while cursor < y1:
            draw.line((x0, cursor, x1, min(cursor + dash, y1)), fill=fill, width=width)
            cursor += dash + gap


def draw_curve(
    rows: Sequence[dict],
    p5: float,
    p95: float,
    path: Path,
    period_label: str,
    weekly_ticks: bool = False,
) -> None:
    from PIL import Image, ImageDraw

    if len(rows) < 2:
        raise RuntimeError("At least two curve observations are required")
    annualized_rows = [row for row in rows if row.get("annualized_basis_percent") is not None]
    if len(annualized_rows) < 2:
        raise RuntimeError("At least two annualized observations are required")
    width, height = 1600, 1160
    image = Image.new("RGB", (width, height), (249, 250, 252))
    draw = ImageDraw.Draw(image)
    left, right = 105, 1540
    annualized_top, annualized_bottom = 180, 605
    raw_top, raw_bottom = 715, 1010
    title_font = _font(31, bold=True)
    label_font = _font(19)
    small_font = _font(16)
    tick_font = _font(14) if weekly_ticks else small_font
    bold_font = _font(19, bold=True)
    draw.text((55, 25), f"IH当月连续合约：过去{period_label}", fill=(24, 38, 58), font=title_font)

    start_date, end_date = rows[0]["date"], rows[-1]["date"]
    calendar_span = max((end_date - start_date).days, 1)

    def x(date_value: dt.date) -> float:
        return left + (right - left) * (date_value - start_date).days / calendar_span

    def panel_scale(values: Sequence[float], top: int, bottom: int, extras: Sequence[float]):
        low = min(list(values) + list(extras))
        high = max(list(values) + list(extras))
        span = max(high - low, 0.5)
        low -= span * 0.10
        high += span * 0.12

        def scale(value: float) -> float:
            return top + (high - value) * (bottom - top) / max(high - low, 1e-9)

        for fraction in (0, 0.25, 0.5, 0.75, 1):
            value = high - (high - low) * fraction
            yy = scale(value)
            draw.line((left, yy, right, yy), fill=(220, 225, 232), width=1)
            draw.text((left - 82, yy - 10), f"{value:.1f}%", fill=(78, 88, 103), font=small_font)
        return scale

    annualized_values = [float(row["annualized_basis_percent"]) for row in annualized_rows]
    raw_values = [float(row["basis_percent"]) for row in rows]
    annualized_y = panel_scale(annualized_values, annualized_top, annualized_bottom, (p5 * 100.0, p95 * 100.0, 0.0))
    raw_y = panel_scale(raw_values, raw_top, raw_bottom, (0.0,))
    draw.text((left, annualized_top - 35), "年化贴水率（主指标）", fill=(35, 49, 68), font=bold_font)
    draw.text((left, raw_top - 35), "原始贴水率（辅助指标）", fill=(35, 49, 68), font=bold_font)

    for row in rows:
        if row.get("roll"):
            xx = x(row["date"])
            draw.line((xx, annualized_top, xx, annualized_bottom), fill=(224, 228, 234), width=1)
            draw.line((xx, raw_top, xx, raw_bottom), fill=(224, 228, 234), width=1)

    for scale in (annualized_y, raw_y):
        zero_y = scale(0.0)
        draw.line((left, zero_y, right, zero_y), fill=(117, 126, 140), width=2)

    p95_y, p5_y = annualized_y(p95 * 100.0), annualized_y(p5 * 100.0)
    _dashed_line(draw, (left, p95_y, right, p95_y), fill=(196, 74, 67), width=2)
    _dashed_line(draw, (left, p5_y, right, p5_y), fill=(67, 116, 185), width=2)
    draw.text((right - 195, p95_y - 27), f"P95 {p95 * 100:.2f}%", fill=(164, 62, 57), font=bold_font)
    draw.text((right - 195, p5_y + 6), f"P5 {p5 * 100:.2f}%", fill=(54, 94, 151), font=bold_font)

    annualized_points = [(x(row["date"]), annualized_y(float(row["annualized_basis_percent"]))) for row in annualized_rows]
    raw_points = [(x(row["date"]), raw_y(float(row["basis_percent"]))) for row in rows]
    draw.line(annualized_points, fill=(32, 98, 175), width=3, joint="curve")
    draw.line(raw_points, fill=(54, 132, 103), width=3, joint="curve")
    latest = rows[-1]
    latest_x = x(latest["date"])
    latest_annualized = latest.get("annualized_basis_pct")
    marker = (
        (196, 74, 67)
        if latest_annualized is not None and latest_annualized >= p95
        else (67, 116, 185)
        if latest_annualized is not None and latest_annualized <= p5
        else (32, 98, 175)
    )
    if latest.get("annualized_basis_percent") is not None:
        latest_y = annualized_y(float(latest["annualized_basis_percent"]))
        draw.ellipse((latest_x - 6, latest_y - 6, latest_x + 6, latest_y + 6), fill=marker)
    latest_raw_y = raw_y(float(latest["basis_percent"]))
    draw.ellipse((latest_x - 6, latest_raw_y - 6, latest_x + 6, latest_raw_y + 6), fill=(54, 132, 103))

    ticks = []
    if weekly_ticks:
        cursor = start_date + dt.timedelta(days=(7 - start_date.weekday()) % 7)
        while cursor <= end_date:
            ticks.append(cursor)
            cursor += dt.timedelta(days=7)
    else:
        cursor = dt.date(start_date.year, 1, 1)
        if cursor < start_date:
            cursor = dt.date(start_date.year, 7, 1)
        if cursor < start_date:
            cursor = dt.date(start_date.year + 1, 1, 1)
        while cursor <= end_date:
            ticks.append(cursor)
            month = 7 if cursor.month == 1 else 1
            year = cursor.year if month == 7 else cursor.year + 1
            cursor = dt.date(year, month, 1)
    for tick in ticks:
        xx = x(tick)
        draw.line((xx, raw_bottom, xx, raw_bottom + 7), fill=(117, 126, 140), width=1)
        tick_text = tick.strftime("%m-%d") if weekly_ticks else tick.strftime("%Y-%m")
        draw.text((xx - 23 if weekly_ticks else xx - 36, raw_bottom + 14), tick_text, fill=(78, 88, 103), font=tick_font)

    session_label = "午盘暂估" if latest.get("is_provisional") else "收盘"
    extreme_label = (
        "年化不可用"
        if latest_annualized is None
        else "极端贴水"
        if latest_annualized >= p95
        else "极端升水"
        if latest_annualized <= p5
        else "正常区间"
    )
    annualized_text = "—" if latest.get("annualized_basis_percent") is None else f"{latest['annualized_basis_percent']:.2f}%"
    info = (
        f"最新 {latest['date'].isoformat()}  {latest['symbol']}  "
        f"年化 {annualized_text}  原始 {latest['basis_percent']:.2f}%  "
        f"剩余{latest['dte']}天  {session_label}  {extreme_label}"
    )
    draw.text((55, 78), info, fill=(35, 49, 68), font=bold_font)
    draw.text(
        (55, 1095),
        "正值为贴水，负值为升水；浅灰竖线表示换月。年化采用365天/剩余自然日，P5/P95仅使用最新观察日前已完成的三年收盘样本。",
        fill=(83, 93, 107),
        font=label_font,
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def _atomic_write_csv(rows: Sequence[dict], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8-sig", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temp_path = Path(handle.name)
        writer = csv.DictWriter(handle, fieldnames=CURVE_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            item = dict(row)
            item["date"] = item["date"].isoformat()
            writer.writerow(item)
    os.replace(temp_path, path)


def _atomic_write_json(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temp_path = Path(handle.name)
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temp_path, path)


def _atomic_draw(
    rows: Sequence[dict],
    p5: float,
    p95: float,
    path: Path,
    period_label: str,
    weekly_ticks: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(delete=False, dir=path.parent, suffix=".png") as handle:
        temp_path = Path(handle.name)
    try:
        draw_curve(rows, p5, p95, temp_path, period_label=period_label, weekly_ticks=weekly_ticks)
        os.replace(temp_path, path)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {"active_extreme": "normal"}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {"active_extreme": "normal"}


def _alert_message(latest: dict, extreme: str, p5: float, p95: float) -> str:
    direction = "极端贴水" if extreme == "extreme_discount" else "极端升水"
    threshold = p95 if extreme == "extreme_discount" else p5
    session = "午盘暂估" if latest.get("is_provisional") else "收盘"
    return (
        f"IH {direction}：{latest['date'].isoformat()} {session}，{latest['symbol']}，"
        f"上证50 {latest['spot_price']:.2f}，期货 {latest['futures_price']:.2f}，"
        f"年化贴水率 {latest['annualized_basis_percent']:.2f}%，原始贴水率 {latest['basis_percent']:.2f}%，"
        f"剩余{latest['dte']}天，三年年化阈值 {threshold * 100:.2f}%。"
    )


def run_curve(
    session: str,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    no_live: bool = False,
    now: Optional[dt.datetime] = None,
) -> dict:
    if session not in ("midday", "close"):
        raise ValueError("session must be midday or close")
    current_time = now or dt.datetime.now(BEIJING_TZ)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=BEIJING_TZ)
    history_rows = load_basis_history(output_dir / HISTORY_CSV)
    base_rows = build_continuous_rows(history_rows)
    rows = merge_final_rows(base_rows, load_existing_final_rows(output_dir / CURVE_CSV))
    live_status = "disabled"
    if not no_live:
        symbol = select_live_symbol(current_time.date())
        quote = fetch_live_pair(symbol, session)
        if quote["date"] == current_time.date():
            previous_symbol = rows[-1]["symbol"] if rows else None
            rows = upsert_live_row(rows, make_live_curve_row(quote, session, previous_symbol))
            live_status = "updated"
        else:
            live_status = "no_new_market_data"
    rows = trim_three_years(rows)
    if not rows:
        raise RuntimeError("No three-year IH continuous series was produced")
    latest = rows[-1]
    p5, p95, threshold_count = compute_prior_thresholds(rows, latest["date"])
    latest_annualized = latest.get("annualized_basis_pct")
    extreme = classify_extreme(float(latest_annualized), p5, p95) if latest_annualized is not None else "unavailable"
    state_path = output_dir / ALERT_STATE_JSON
    if latest_annualized is None:
        state, notification_required = _load_state(state_path), False
    else:
        state, notification_required = update_alert_state(_load_state(state_path), latest, extreme)
    generated_at = current_time.astimezone(BEIJING_TZ).isoformat()
    summary = {
        "generated_at": generated_at,
        "status": "ok",
        "live_status": live_status,
        "latest_date": latest["date"].isoformat(),
        "session": latest["session"],
        "is_provisional": bool(latest["is_provisional"]),
        "symbol": latest["symbol"],
        "spot_price": latest["spot_price"],
        "futures_price": latest["futures_price"],
        "basis_pct": latest["basis_pct"],
        "basis_percent": latest["basis_percent"],
        "expiry": latest["expiry"].isoformat() if isinstance(latest["expiry"], dt.date) else latest["expiry"],
        "dte": latest["dte"],
        "annualized_basis_pct": latest_annualized,
        "annualized_basis_percent": latest.get("annualized_basis_percent"),
        "annualized_p5": p5,
        "annualized_p5_percent": p5 * 100.0,
        "annualized_p95": p95,
        "annualized_p95_percent": p95 * 100.0,
        "p5": p5,
        "p5_percent": p5 * 100.0,
        "p95": p95,
        "p95_percent": p95 * 100.0,
        "threshold_observations": threshold_count,
        "extreme": extreme,
        "notification_required": notification_required,
        "notification_message": _alert_message(latest, extreme, p5, p95) if notification_required else None,
        "quote_timestamp": latest.get("quote_timestamp") or None,
        "outputs": {
            "chart_3y": CURVE_PNG,
            "chart_3m": CURVE_3M_PNG,
            "csv": CURVE_CSV,
            "latest": LATEST_JSON,
        },
    }
    three_month_rows = trim_months(rows, 3)
    _atomic_draw(rows, p5, p95, output_dir / CURVE_PNG, period_label="三年")
    _atomic_draw(
        three_month_rows,
        p5,
        p95,
        output_dir / CURVE_3M_PNG,
        period_label="三个月",
        weekly_ticks=True,
    )
    _atomic_write_csv(rows, output_dir / CURVE_CSV)
    _atomic_write_json(summary, output_dir / LATEST_JSON)
    _atomic_write_json(state, state_path)
    return summary
