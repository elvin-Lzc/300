from __future__ import annotations

import datetime as dt
import csv
from pathlib import Path
from typing import Optional

from .core import compute_basis_rows
from .data import (
    DEFAULT_CACHE_DIR,
    DEFAULT_OUTPUT_DIR,
    fetch_eastmoney_spot,
    fetch_futures,
    fetch_sina_spot_crosscheck,
    validate_spot_crosscheck,
)
from .report import build_outputs


def _load_spot_output_cache(path: Path, start: dt.date, end: dt.date) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            date_value = dt.datetime.strptime(row["date"], "%Y-%m-%d").date()
            if not start <= date_value <= end:
                continue
            item = {"date": date_value, "source": row.get("source") or "cached_eastmoney_000016"}
            for key in ("open", "high", "low", "close", "volume", "amount"):
                item[key] = float(row[key]) if row.get(key) not in (None, "") else None
            rows.append(item)
    return rows


def run_research(
    start: dt.date = dt.date(2015, 4, 16),
    end: Optional[dt.date] = None,
    source: str = "auto",
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    refresh: bool = False,
) -> dict:
    end = end or dt.date.today()
    futures_rows, source_meta = fetch_futures(
        start=start,
        end=end,
        source=source,
        cache_dir=cache_dir,
        refresh=refresh,
    )
    try:
        spot_rows = fetch_eastmoney_spot(start, end)
        spot_cache_fallback = False
    except Exception:
        spot_rows = _load_spot_output_cache(output_dir / "sse50_spot_history.csv", start, end)
        if not spot_rows:
            raise
        spot_cache_fallback = True
    try:
        secondary_spot = fetch_sina_spot_crosscheck()
        crosscheck = validate_spot_crosscheck(spot_rows, secondary_spot)
    except Exception as exc:
        crosscheck = {
            "common_dates": 0,
            "passed": False,
            "error": str(exc),
        }
    basis_rows = compute_basis_rows(futures_rows, spot_rows)
    if not basis_rows:
        raise RuntimeError("No aligned IH/SSE 50 rows were produced")
    source_meta.update(
        {
            "spot_source": "eastmoney_000016",
            "spot_cache_fallback": spot_cache_fallback,
            "spot_crosscheck_source": "sina_sh000016_crosscheck",
            "futures_rows": len(futures_rows),
            "aligned_rows": len(basis_rows),
        }
    )
    return build_outputs(basis_rows, spot_rows, source_meta, crosscheck, output_dir)
