from __future__ import annotations

import csv
import datetime as dt
import io
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


PROJECT_ROOT = Path(os.getenv("IH_BASIS_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
DEFAULT_OUTPUT_DIR = PROJECT_ROOT / "outputs" / "ih_basis"
DEFAULT_CACHE_DIR = DEFAULT_OUTPUT_DIR / "cache"

CFFEX_MONTH_URLS = (
    "https://www.cffex.com.cn/sj/historysj/{month}/zip/{month}.zip",
    "http://www.cffex.com.cn/sj/historysj/{month}/zip/{month}.zip",
)
SINA_FUTURES_URL = (
    "https://stock2.finance.sina.com.cn/futures/api/jsonp.php/"
    "var%20_V21052021_4_12=/InnerFuturesNewService.getDailyKLine"
)
EASTMONEY_SPOT_URL = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
SINA_SPOT_URL = (
    "https://quotes.sina.cn/cn/api/jsonp_v2.php/var%20_sh000016_5_2026_7_18=/"
    "CN_MarketDataService.getKLineData"
)


class DataError(RuntimeError):
    pass


def _http_get(url: str, params: Optional[dict] = None, timeout: int = 20, attempts: int = 3) -> bytes:
    if params:
        separator = "&" if "?" in url else "?"
        url = url + separator + urllib.parse.urlencode(params)
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 IH-basis-research/1.0",
            "Accept": "*/*",
            "Referer": "https://finance.sina.com.cn/",
        },
    )
    last_error = None
    for attempt in range(attempts):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read()
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(0.6 * (attempt + 1))
    raise DataError(f"Request failed: {url}: {last_error}") from last_error


def _decode(raw: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "gb2312"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def _float(value, default: Optional[float] = None) -> Optional[float]:
    if value is None:
        return default
    text = str(value).strip().replace(",", "")
    if not text or text in ("-", "--"):
        return default
    try:
        return float(text)
    except ValueError:
        return default


def _date(value: str) -> dt.date:
    value = value.strip()
    for pattern in ("%Y-%m-%d", "%Y%m%d", "%Y/%m/%d"):
        try:
            return dt.datetime.strptime(value, pattern).date()
        except ValueError:
            continue
    raise ValueError(f"Invalid date: {value}")


def _month_range(start: dt.date, end: dt.date) -> Iterable[str]:
    year, month = start.year, start.month
    while (year, month) <= (end.year, end.month):
        yield f"{year:04d}{month:02d}"
        month += 1
        if month > 12:
            month = 1
            year += 1


def _add_months(value: dt.date, count: int) -> dt.date:
    total = value.year * 12 + value.month - 1 + count
    return dt.date(total // 12, total % 12 + 1, 1)


def _contract_symbols(start: dt.date, end: dt.date) -> List[str]:
    first = dt.date(max(2015, start.year), start.month, 1)
    if first < dt.date(2015, 5, 1):
        first = dt.date(2015, 5, 1)
    last = _add_months(end, 9)
    return [f"IH{month[2:]}" for month in _month_range(first, last)]


def _parse_cffex_csv(raw: bytes, trade_date: dt.date) -> List[dict]:
    text = _decode(raw)
    reader = csv.reader(io.StringIO(text))
    rows = list(reader)
    if not rows:
        return []
    output = []
    for values in rows[1:]:
        if len(values) < 11:
            continue
        symbol = values[0].strip().upper()
        if not re.fullmatch(r"IH\d{4}", symbol):
            continue
        close = _float(values[8])
        if close is None or close <= 0:
            continue
        output.append(
            {
                "date": trade_date,
                "symbol": symbol,
                "open": _float(values[1]),
                "high": _float(values[2]),
                "low": _float(values[3]),
                "close": close,
                "volume": _float(values[4], 0.0),
                "turnover": _float(values[5]),
                "open_interest": _float(values[6], 0.0),
                "settle": _float(values[9]),
                "pre_settle": _float(values[10]),
                "source": "cffex_official_month_zip",
            }
        )
    return output


def _read_cffex_zip(raw: bytes) -> List[dict]:
    if not raw.startswith(b"PK"):
        raise DataError("CFFEX response is not a ZIP file")
    output = []
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        for name in archive.namelist():
            match = re.search(r"(\d{8})_1\.csv$", name, re.IGNORECASE)
            if not match:
                continue
            trade_date = _date(match.group(1))
            output.extend(_parse_cffex_csv(archive.read(name), trade_date))
    return output


def fetch_cffex_futures(
    start: dt.date,
    end: dt.date,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    probe_timeout: int = 6,
) -> List[dict]:
    cache_dir.mkdir(parents=True, exist_ok=True)
    months = list(_month_range(dt.date(start.year, start.month, 1), dt.date(end.year, end.month, 1)))
    if not months:
        return []
    probe_month = months[-2] if len(months) > 1 else months[-1]
    probe_path = cache_dir / "cffex" / f"{probe_month}.zip"
    if not probe_path.exists():
        probe_raw = None
        errors = []
        for template in CFFEX_MONTH_URLS:
            try:
                probe_raw = _http_get(template.format(month=probe_month), timeout=probe_timeout, attempts=1)
                if probe_raw.startswith(b"PK"):
                    break
            except DataError as exc:
                errors.append(str(exc))
        if not probe_raw or not probe_raw.startswith(b"PK"):
            raise DataError("CFFEX official month ZIP is unreachable; " + "; ".join(errors[-2:]))
        probe_path.parent.mkdir(parents=True, exist_ok=True)
        probe_path.write_bytes(probe_raw)

    output = []
    for month in months:
        path = cache_dir / "cffex" / f"{month}.zip"
        raw = path.read_bytes() if path.exists() else None
        if raw is None:
            errors = []
            for template in CFFEX_MONTH_URLS:
                try:
                    raw = _http_get(template.format(month=month), timeout=20, attempts=1)
                    if raw.startswith(b"PK"):
                        path.parent.mkdir(parents=True, exist_ok=True)
                        path.write_bytes(raw)
                        break
                except DataError as exc:
                    errors.append(str(exc))
            if raw is None or not raw.startswith(b"PK"):
                raise DataError(f"Unable to download CFFEX month {month}: {'; '.join(errors[-2:])}")
        output.extend(_read_cffex_zip(raw))
    return [row for row in output if start <= row["date"] <= end]


def _extract_jsonp_array(text: str) -> list:
    start = text.find("[")
    end = text.rfind("]")
    if start < 0 or end < start:
        return []
    return json.loads(text[start : end + 1])


def fetch_sina_contract(symbol: str, timeout: int = 20) -> List[dict]:
    raw = _http_get(
        SINA_FUTURES_URL,
        params={"symbol": symbol, "type": "2021_04_12"},
        timeout=timeout,
    )
    output = []
    for item in _extract_jsonp_array(_decode(raw)):
        close = _float(item.get("c"))
        if close is None or close <= 0:
            continue
        settle = _float(item.get("s"))
        output.append(
            {
                "date": _date(item["d"]),
                "symbol": symbol,
                "open": _float(item.get("o")),
                "high": _float(item.get("h")),
                "low": _float(item.get("l")),
                "close": close,
                "volume": _float(item.get("v"), 0.0),
                "turnover": None,
                "open_interest": _float(item.get("p"), 0.0),
                "settle": settle if settle and settle > 0 else None,
                "pre_settle": None,
                "source": "sina_free_contract_history",
            }
        )
    return output


def fetch_sina_futures(
    start: dt.date,
    end: dt.date,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    delay_seconds: float = 0.12,
    refresh: bool = False,
) -> List[dict]:
    contract_dir = cache_dir / "sina_contracts"
    contract_dir.mkdir(parents=True, exist_ok=True)
    output = []
    symbols = _contract_symbols(start, end)
    refresh_from = _add_months(dt.date(end.year, end.month, 1), -2)
    for index, symbol in enumerate(symbols):
        path = contract_dir / f"{symbol}.json"
        rows = None
        symbol_month = dt.date(2000 + int(symbol[2:4]), int(symbol[4:6]), 1)
        should_refresh = refresh or symbol_month >= refresh_from
        if path.exists() and not should_refresh:
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                rows = [{**row, "date": _date(row["date"])} for row in payload]
            except (json.JSONDecodeError, KeyError, ValueError):
                rows = None
        if rows is None:
            try:
                rows = fetch_sina_contract(symbol)
            except DataError:
                rows = []
            serializable = [{**row, "date": row["date"].isoformat()} for row in rows]
            path.write_text(json.dumps(serializable, ensure_ascii=False), encoding="utf-8")
            if index + 1 < len(symbols):
                time.sleep(delay_seconds)
        output.extend(row for row in rows if start <= row["date"] <= end)
    if not output:
        raise DataError("No IH contract rows returned from Sina")
    unique = {(row["date"], row["symbol"]): row for row in output}
    return sorted(unique.values(), key=lambda row: (row["date"], row["symbol"]))


def fetch_futures(
    start: dt.date,
    end: dt.date,
    source: str = "auto",
    cache_dir: Path = DEFAULT_CACHE_DIR,
    refresh: bool = False,
) -> Tuple[List[dict], dict]:
    source = source.lower()
    if source not in ("auto", "cffex", "sina"):
        raise ValueError("source must be auto, cffex, or sina")
    cffex_error = None
    if source in ("auto", "cffex"):
        try:
            rows = fetch_cffex_futures(start, end, cache_dir=cache_dir)
            if rows:
                return rows, {"futures_source": "cffex_official_month_zip", "fallback": False}
        except DataError as exc:
            cffex_error = str(exc)
            if source == "cffex":
                raise
    rows = fetch_sina_futures(start, end, cache_dir=cache_dir, refresh=refresh)
    return rows, {
        "futures_source": "sina_free_contract_history",
        "fallback": True,
        "cffex_error": cffex_error,
        "settlement_available": any(row.get("settle") for row in rows),
    }


def fetch_eastmoney_spot(start: dt.date, end: dt.date) -> List[dict]:
    raw = _http_get(
        EASTMONEY_SPOT_URL,
        params={
            "secid": "1.000016",
            "klt": "101",
            "fqt": "0",
            "lmt": "100000",
            "beg": start.strftime("%Y%m%d"),
            "end": end.strftime("%Y%m%d"),
            "fields1": "f1,f2,f3,f4,f5,f6,f7,f8",
            "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
        },
    )
    payload = json.loads(_decode(raw))
    klines = ((payload.get("data") or {}).get("klines") or [])
    output = []
    for line in klines:
        values = line.split(",")
        if len(values) < 7:
            continue
        output.append(
            {
                "date": _date(values[0]),
                "open": _float(values[1]),
                "close": _float(values[2]),
                "high": _float(values[3]),
                "low": _float(values[4]),
                "volume": _float(values[5], 0.0),
                "amount": _float(values[6]),
                "source": "eastmoney_000016",
            }
        )
    if not output:
        raise DataError("No SSE 50 spot rows returned from Eastmoney")
    return output


def fetch_sina_spot_crosscheck() -> List[dict]:
    raw = _http_get(
        SINA_SPOT_URL,
        params={"symbol": "sh000016", "scale": "240", "ma": "no", "datalen": "1023"},
    )
    output = []
    for item in _extract_jsonp_array(_decode(raw)):
        output.append(
            {
                "date": _date(item["day"]),
                "open": _float(item.get("open")),
                "high": _float(item.get("high")),
                "low": _float(item.get("low")),
                "close": _float(item.get("close")),
                "volume": _float(item.get("volume"), 0.0),
                "source": "sina_sh000016_crosscheck",
            }
        )
    return output


def validate_spot_crosscheck(primary: Sequence[dict], secondary: Sequence[dict], tolerance: float = 0.1) -> dict:
    first = {row["date"]: float(row["close"]) for row in primary}
    second = {row["date"]: float(row["close"]) for row in secondary if row.get("close") is not None}
    common = sorted(set(first) & set(second))
    differences = [abs(first[date_value] - second[date_value]) for date_value in common]
    max_difference = max(differences) if differences else None
    mismatch_count = sum(difference > tolerance for difference in differences)
    return {
        "common_dates": len(common),
        "tolerance_points": tolerance,
        "max_difference_points": max_difference,
        "mismatch_count": mismatch_count,
        "passed": bool(common) and mismatch_count == 0,
    }


def save_csv(rows: Sequence[dict], path: Path, fields: Sequence[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(fields), extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            item = dict(row)
            for key, value in list(item.items()):
                if isinstance(value, (dt.date, dt.datetime)):
                    item[key] = value.isoformat()
            writer.writerow(item)


def load_csv(path: Path) -> List[dict]:
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))
