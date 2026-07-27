from __future__ import annotations

import csv
import datetime as dt
import json
import math
import os
import re
import smtplib
import ssl
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

from .curve import (
    BEIJING_TZ,
    HISTORY_CSV,
    LIVE_QUOTE_URL,
    annualized_basis_rate,
    basis_rate,
    build_continuous_rows,
    compute_prior_thresholds,
    expiry_for_symbol,
    load_basis_history,
    parse_live_payload,
    select_live_symbol,
)
from .data import DEFAULT_OUTPUT_DIR, _decode, _http_get
from .dynamic_selection import (
    CANDIDATES_CSV,
    SELECTION_METHOD,
    SELECTION_SCHEMA_VERSION,
    SELECTION_STATE_JSON,
    ThresholdBook,
    classify_basis_level,
    default_selection_state,
    listed_contract_symbol_candidates,
    listed_contract_universe_options,
    load_dynamic_thresholds,
    make_candidate_rows,
    migrate_selection_state,
    select_candidate,
    threshold_summary,
)
from .minute_history import THRESHOLD_VERSION, compute_minute_thresholds
from .monitor import load_env_file, missing_smtp_env, send_email


MINUTES_CSV = "ih_realtime_basis_minutes.csv"
DAILY_CLOSES_CSV = "ih_realtime_daily_closes.csv"
LATEST_JSON = "ih_realtime_latest.json"
ALERT_STATE_JSON = "ih_realtime_alert_state.json"
RUNTIME_STATUS_JSON = "ih_realtime_runtime_status.json"
PID_JSON = "ih_realtime_monitor.pid.json"
STOP_FILE = "ih_realtime_monitor.stop"
LOCK_FILE = "ih_realtime_monitor.lock"
ALERT_SCHEMA_VERSION = 3
ALERT_METRIC = "annualized_basis_pct"
POLL_INTERVAL_SECONDS = 60
MAX_QUOTE_AGE_SECONDS = 90

PROJECT_ROOT = Path(os.getenv("IH_BASIS_PROJECT_ROOT", Path(__file__).resolve().parents[1]))
IH_CONFIG_PATH = PROJECT_ROOT / "ih_basis" / "config.env"
FALLBACK_CONFIG_PATH = PROJECT_ROOT / "monitor" / "config.env"

CSV_FIELDS = (
    "quote_timestamp",
    "spot_quote_timestamp",
    "futures_quote_timestamp",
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
    "net_annualized_basis_pct",
    "net_annualized_basis_percent",
    "annualized_p5",
    "annualized_p5_percent",
    "annualized_p10",
    "annualized_p10_percent",
    "annualized_p20",
    "annualized_p20_percent",
    "annualized_p80",
    "annualized_p80_percent",
    "annualized_p90",
    "annualized_p90_percent",
    "annualized_p95",
    "annualized_p95_percent",
    "threshold_observations",
    "threshold_source",
    "threshold_version",
    "threshold_fallback_reason",
    "slot",
    "calendar_month",
    "volume",
    "open_interest",
    "liquidity_rank_after_front_exclusion",
    "selection_reason",
    "entry_confirmation_count",
    "exit_confirmation_count",
    "alert_level",
    "notified_levels",
    "extreme",
    "spot_source",
    "futures_source",
)

DAILY_CLOSE_FIELDS = CSV_FIELDS

CANDIDATE_FIELDS = (
    "quote_timestamp",
    "spot_quote_timestamp",
    "futures_quote_timestamp",
    "date",
    "symbol",
    "expiry",
    "dte",
    "slot",
    "calendar_month",
    "spot_price",
    "futures_price",
    "volume",
    "open_interest",
    "basis_pct",
    "basis_percent",
    "annualized_basis_pct",
    "annualized_basis_percent",
    "net_annualized_basis_pct",
    "net_annualized_basis_percent",
    "annualized_p5",
    "annualized_p5_percent",
    "annualized_p10",
    "annualized_p10_percent",
    "annualized_p20",
    "annualized_p20_percent",
    "annualized_p80",
    "annualized_p80_percent",
    "annualized_p90",
    "annualized_p90_percent",
    "annualized_p95",
    "annualized_p95_percent",
    "threshold_observations",
    "threshold_source",
    "threshold_version",
    "threshold_fallback_reason",
    "liquidity_rank_after_front_exclusion",
    "excluded_front",
    "eligible",
    "candidate_pool",
    "selected",
    "selection_reason",
    "entry_confirmation_count",
    "exit_confirmation_count",
    "alert_level",
    "extreme",
    "spot_source",
    "futures_source",
    "checked_at",
)


class RealtimeMonitorError(RuntimeError):
    pass


class StaleQuoteError(RealtimeMonitorError):
    def __init__(self, message: str, quote_date: Optional[dt.date] = None):
        super().__init__(message)
        self.quote_date = quote_date


class ThresholdInfo:
    def __init__(
        self,
        p5: float,
        p95: float,
        count: int,
        source: str,
        version: str,
        fallback_reason: Optional[str] = None,
    ):
        self.p5 = float(p5)
        self.p95 = float(p95)
        self.count = int(count)
        self.source = source
        self.version = version
        self.fallback_reason = fallback_reason

    def __iter__(self):
        yield self.p5
        yield self.p95
        yield self.count

    def __getitem__(self, index: int):
        return (self.p5, self.p95, self.count)[index]


def _threshold_details(thresholds) -> tuple[float, float, float, float, float, float, int, str, str, Optional[str]]:
    p5, p95, count = thresholds
    return (
        float(p5),
        float(getattr(thresholds, "p10", p5)),
        float(getattr(thresholds, "p20", p5)),
        float(getattr(thresholds, "p80", p95)),
        float(getattr(thresholds, "p90", p95)),
        float(p95),
        int(count),
        getattr(thresholds, "source", "daily_close_legacy"),
        getattr(thresholds, "version", "daily_close_v1"),
        getattr(thresholds, "fallback_reason", None),
    )


def beijing_now() -> dt.datetime:
    return dt.datetime.now(BEIJING_TZ)


def normalize_now(value: Optional[dt.datetime]) -> dt.datetime:
    current = value or beijing_now()
    if current.tzinfo is None:
        current = current.replace(tzinfo=BEIJING_TZ)
    return current.astimezone(BEIJING_TZ)


def market_phase(current: dt.datetime) -> str:
    current = normalize_now(current)
    if current.weekday() >= 5:
        return "closed"
    value = current.time().replace(tzinfo=None)
    if value < dt.time(9, 30):
        return "premarket"
    if value < dt.time(11, 31):
        return "morning"
    if value < dt.time(13, 0):
        return "lunch"
    if value < dt.time(15, 1):
        return "afternoon"
    if value < dt.time(15, 2):
        return "closing"
    return "closed"


def load_smtp_config() -> None:
    # load_env_file never overwrites an existing environment variable. Loading
    # the IH-specific file first therefore gives it precedence over the shared
    # copper/aluminum monitor configuration.
    load_env_file(IH_CONFIG_PATH)
    load_env_file(FALLBACK_CONFIG_PATH)


def check_email_connection() -> dict:
    load_smtp_config()
    missing = missing_smtp_env()
    if missing:
        raise RealtimeMonitorError("SMTP environment is missing: " + ", ".join(missing))
    host = os.environ["SMTP_HOST"]
    port = int(os.environ["SMTP_PORT"])
    use_ssl = os.getenv("SMTP_SSL", "auto").lower() in ("1", "true", "yes") or port == 465
    if use_ssl:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
    return {
        "status": "ok",
        "host": host,
        "port": port,
        "ssl": use_ssl,
        "mail_to": os.environ["MAIL_TO"],
        "message_sent": False,
    }


def _atomic_write_json(payload: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", encoding="utf-8", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temporary = Path(handle.name)
        json.dump(payload, handle, ensure_ascii=False, indent=2)
    os.replace(temporary, path)


def _load_json(path: Path, default: dict) -> dict:
    if not path.exists():
        return dict(default)
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, dict) else dict(default)
    except (OSError, json.JSONDecodeError):
        return dict(default)


def default_alert_state() -> dict:
    return {
        "schema_version": ALERT_SCHEMA_VERSION,
        "metric": ALERT_METRIC,
        "selection_method": SELECTION_METHOD,
        "armed": True,
        "episode_active": False,
        "episode_side": None,
        "active_level": "normal",
        "active_extreme": "normal",
        "notified_levels": [],
    }


def _level_side(level: str) -> Optional[str]:
    if level in ("deep_discount", "extreme_discount"):
        return "discount"
    if level in ("deep_premium", "extreme_premium"):
        return "premium"
    return None


def _migrate_alert_state(state: dict) -> dict:
    if state.get("metric") != ALERT_METRIC:
        return default_alert_state()
    if state.get("schema_version") in (1, 2):
        migrated = default_alert_state()
        for key in (
            "last_evaluated_quote_timestamp",
            "last_notified_direction",
            "last_notified_quote_timestamp",
            "last_notified_at",
            "last_email_status",
            "last_email_error",
        ):
            if key in state:
                migrated[key] = state[key]
        old_level = state.get("active_extreme", "normal")
        old_side = _level_side(old_level)
        if old_side is not None:
            migrated.update(
                episode_active=True,
                episode_side=old_side,
                active_level=old_level,
                active_extreme=old_level,
            )
            if not bool(state.get("armed", True)):
                migrated["notified_levels"] = [f"deep_{old_side}", f"extreme_{old_side}"]
                migrated["armed"] = False
        return migrated
    if state.get("schema_version") != ALERT_SCHEMA_VERSION:
        return default_alert_state()
    migrated = default_alert_state()
    migrated.update(state)
    migrated["notified_levels"] = list(dict.fromkeys(migrated.get("notified_levels") or []))
    migrated["selection_method"] = SELECTION_METHOD
    return migrated


def load_alert_state(path: Path) -> dict:
    return _migrate_alert_state(_load_json(path, default_alert_state()))


def evaluate_alert_state(state: dict, level: str, quote_timestamp: str) -> tuple[dict, bool]:
    updated = _migrate_alert_state(state)
    updated.update(
        {
            "schema_version": ALERT_SCHEMA_VERSION,
            "metric": ALERT_METRIC,
            "selection_method": SELECTION_METHOD,
            "active_level": level,
            "active_extreme": level,
            "last_evaluated_quote_timestamp": quote_timestamp,
        }
    )
    if level == "normal":
        updated.update(
            armed=True,
            episode_active=False,
            episode_side=None,
            notified_levels=[],
        )
        return updated, False
    side = _level_side(level)
    if side is None:
        return updated, False
    if not updated.get("episode_active"):
        updated.update(episode_active=True, episode_side=side, notified_levels=[])
    elif updated.get("episode_side") != side:
        # Preserve the existing continuous-event rule: a direct side-to-side
        # jump does not rearm until a valid normal observation occurs.
        updated["armed"] = False
        return updated, False
    notified = set(updated.get("notified_levels") or [])
    should_notify = level not in notified
    if level.startswith("deep_") and f"extreme_{side}" not in notified:
        updated["armed"] = True
    else:
        updated["armed"] = should_notify
    return updated, should_notify


def mark_email_sent(state: dict, row: dict, sent_at: dt.datetime) -> dict:
    updated = _migrate_alert_state(state)
    level = row.get("alert_level") or row.get("extreme")
    side = _level_side(level)
    notified = set(updated.get("notified_levels") or [])
    if level in ("extreme_discount", "extreme_premium") and side is not None:
        notified.add(f"deep_{side}")
    if level in ("deep_discount", "extreme_discount", "deep_premium", "extreme_premium"):
        notified.add(level)
    updated.update(
        {
            "armed": bool(side is not None and f"extreme_{side}" not in notified),
            "notified_levels": sorted(notified),
            "last_notified_level": level,
            "last_notified_direction": level,
            "last_notified_quote_timestamp": row["quote_timestamp"],
            "last_notified_at": normalize_now(sent_at).isoformat(),
            "last_email_status": "sent",
            "last_email_error": None,
        }
    )
    return updated


def mark_email_failed(state: dict, error: Exception) -> dict:
    updated = _migrate_alert_state(state)
    updated.update({"armed": True, "last_email_status": "failed", "last_email_error": str(error)})
    return updated


def fetch_realtime_pair(symbol: str) -> dict:
    raw = _http_get(LIVE_QUOTE_URL.format(symbol=symbol), timeout=20, attempts=2)
    return parse_live_payload(_decode(raw), symbol)


def parse_realtime_universe(payload: str, symbols: Sequence[str], allow_missing: bool = False) -> list[dict]:
    quotes = []
    for symbol in symbols:
        try:
            quote = parse_live_payload(payload, symbol)
        except RuntimeError:
            if allow_missing:
                continue
            raise
        match = re.search(rf'var hq_str_nf_{re.escape(symbol)}="([^"]*)";', payload)
        if not match:
            if allow_missing:
                continue
            raise RealtimeMonitorError(f"Sina live response is missing {symbol}")
        fields = match.group(1).split(",")
        if len(fields) < 38:
            raise RealtimeMonitorError(f"Sina live response has an unexpected {symbol} field layout")
        try:
            quote["volume"] = float(fields[4])
            quote["open_interest"] = float(fields[6])
        except (TypeError, ValueError, IndexError) as exc:
            raise RealtimeMonitorError(f"Invalid {symbol} volume/open-interest fields: {exc}") from exc
        quote["quote_timestamp"] = max(quote["spot_quote_timestamp"], quote["futures_quote_timestamp"])
        quotes.append(quote)
    return quotes


def select_active_universe(quotes: Sequence[dict], current: dt.datetime) -> list[dict]:
    current = normalize_now(current)
    usable = {}
    for quote in quotes:
        try:
            values = (float(quote["spot_price"]), float(quote["futures_price"]), float(quote["open_interest"]))
        except (KeyError, TypeError, ValueError):
            continue
        if quote.get("date") == current.date() and all(math.isfinite(value) and value > 0 for value in values):
            usable[quote["symbol"]] = quote
    for option in listed_contract_universe_options(current.date()):
        if all(symbol in usable for symbol in option):
            return [usable[symbol] for symbol in option]
    # Preserve a complete stale universe when current-date quotes are absent;
    # freshness validation can then expose the prior quote date while the
    # resident loop continues retrying instead of treating an empty response
    # as proof of a holiday.
    parsed_by_symbol = {quote["symbol"]: quote for quote in quotes}
    for option in listed_contract_universe_options(current.date()):
        if all(symbol in parsed_by_symbol for symbol in option):
            return [parsed_by_symbol[symbol] for symbol in option]
    return list(usable.values()) or quotes


def fetch_realtime_universe(current: dt.datetime) -> list[dict]:
    current = normalize_now(current)
    symbols = listed_contract_symbol_candidates(current.date())
    url = "http://hq.sinajs.cn/list=" + ",".join([*(f"nf_{symbol}" for symbol in symbols), "sh000016"])
    raw = _http_get(url, timeout=20, attempts=2)
    quotes = parse_realtime_universe(_decode(raw), symbols, allow_missing=True)
    return select_active_universe(quotes, current)


def validate_quote_freshness(quote: dict, current: dt.datetime, max_age_seconds: int = MAX_QUOTE_AGE_SECONDS) -> None:
    current = normalize_now(current)
    quote_date = quote["date"]
    if quote_date != current.date():
        raise StaleQuoteError(
            f"Quote date is {quote_date.isoformat()}, expected {current.date().isoformat()}",
            quote_date=quote_date,
        )
    for label, value in (("IH", quote["futures_time"]), ("SSE50", quote["spot_time"])):
        timestamp = dt.datetime.combine(quote_date, value, tzinfo=BEIJING_TZ)
        age = (current - timestamp).total_seconds()
        if age < -10 or age > max_age_seconds:
            raise StaleQuoteError(
                f"{label} quote is stale or future-dated: timestamp={timestamp.isoformat()}, age={age:.0f}s",
                quote_date=quote_date,
            )


def validate_universe_freshness(quotes: Sequence[dict], current: dt.datetime) -> None:
    current = normalize_now(current)
    by_symbol = {quote.get("symbol"): quote for quote in quotes}
    options = listed_contract_universe_options(current.date())
    expected = next((list(option) for option in options if set(option) == set(by_symbol)), None)
    if expected is None:
        option_text = " or ".join(",".join(option) for option in options)
        raise StaleQuoteError(
            f"IH universe does not match an active four-contract set; got {','.join(sorted(str(key) for key in by_symbol))}; "
            f"expected {option_text}"
        )
    front_symbol = min(expected, key=lambda symbol: (expiry_for_symbol(symbol), symbol))
    for symbol in expected:
        quote = by_symbol[symbol]
        validate_quote_freshness(quote, current)
        try:
            spot_price = float(quote["spot_price"])
            futures_price = float(quote["futures_price"])
            open_interest = float(quote["open_interest"])
            dte = (expiry_for_symbol(symbol) - quote["date"]).days
        except (KeyError, TypeError, ValueError) as exc:
            raise StaleQuoteError(f"Invalid IH universe fields for {symbol}: {exc}", quote_date=quote.get("date")) from exc
        if not all(math.isfinite(value) and value > 0 for value in (spot_price, futures_price, open_interest)):
            raise StaleQuoteError(f"Invalid IH price/open interest for {symbol}", quote_date=quote.get("date"))
        if symbol != front_symbol and dte < 5:
            raise StaleQuoteError(f"IH contract {symbol} has only {dte} natural days remaining", quote_date=quote.get("date"))


def load_thresholds(output_dir: Path, observation_date: dt.date) -> ThresholdInfo:
    minute_error = None
    try:
        p5, p95, count, metadata = compute_minute_thresholds(output_dir, observation_date)
        return ThresholdInfo(
            p5,
            p95,
            count,
            source="minute_1m_all_valid",
            version=str(metadata.get("threshold_version") or THRESHOLD_VERSION),
        )
    except Exception as exc:
        minute_error = str(exc)
    history = load_basis_history(output_dir / HISTORY_CSV)
    continuous = build_continuous_rows(history)
    by_date = {row["date"]: row for row in continuous}
    for row in load_daily_closes(output_dir / DAILY_CLOSES_CSV):
        # Official/research history wins when both sources contain a date.
        by_date.setdefault(row["date"], row)
    p5, p95, count = compute_prior_thresholds([by_date[key] for key in sorted(by_date)], observation_date)
    return ThresholdInfo(
        p5,
        p95,
        count,
        source="daily_close_fallback",
        version="daily_close_v1",
        fallback_reason=minute_error,
    )


def load_daily_closes(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        for raw in csv.DictReader(handle):
            try:
                annualized = raw.get("annualized_basis_pct")
                rows.append(
                    {
                        **raw,
                        "date": dt.date.fromisoformat(raw["date"]),
                        "annualized_basis_pct": float(annualized) if annualized not in (None, "") else None,
                        "is_provisional": False,
                    }
                )
            except (KeyError, TypeError, ValueError):
                continue
    return rows


def load_selection_state(path: Path) -> dict:
    return migrate_selection_state(_load_json(path, default_selection_state()))


def upsert_daily_close(row: dict, path: Path) -> None:
    existing = {}
    if path.exists():
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            for item in csv.DictReader(handle):
                if item.get("date"):
                    existing[item["date"]] = item
    existing[row["date"]] = {key: row.get(key) for key in DAILY_CLOSE_FIELDS}
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8-sig", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temporary = Path(handle.name)
        writer = csv.DictWriter(handle, fieldnames=DAILY_CLOSE_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for date_text in sorted(existing):
            writer.writerow(existing[date_text])
    os.replace(temporary, path)


def is_final_close_row(row: dict) -> bool:
    try:
        futures_timestamp = dt.datetime.fromisoformat(row["futures_quote_timestamp"])
        return futures_timestamp.time() >= dt.time(15, 0)
    except (KeyError, TypeError, ValueError):
        return False


def make_realtime_row(quote: dict, current: dt.datetime, thresholds) -> dict:
    symbol = quote["symbol"]
    expiry = expiry_for_symbol(symbol)
    dte = (expiry - quote["date"]).days
    rate = basis_rate(quote["spot_price"], quote["futures_price"])
    annualized = annualized_basis_rate(rate, dte)
    p5, p10, p20, p80, p90, p95, count, threshold_source, threshold_version, fallback_reason = _threshold_details(thresholds)
    level = classify_basis_level(annualized, p10, p20, p80, p90, rate)
    quote_timestamp = max(quote["spot_quote_timestamp"], quote["futures_quote_timestamp"])
    return {
        "quote_timestamp": quote_timestamp,
        "spot_quote_timestamp": quote["spot_quote_timestamp"],
        "futures_quote_timestamp": quote["futures_quote_timestamp"],
        "date": quote["date"].isoformat(),
        "symbol": symbol,
        "expiry": expiry.isoformat(),
        "dte": dte,
        "spot_price": float(quote["spot_price"]),
        "futures_price": float(quote["futures_price"]),
        "basis_pct": rate,
        "basis_percent": rate * 100.0,
        "annualized_basis_pct": annualized,
        "annualized_basis_percent": annualized * 100.0 if annualized is not None else None,
        "annualized_p5": p5,
        "annualized_p5_percent": p5 * 100.0,
        "annualized_p10": p10,
        "annualized_p10_percent": p10 * 100.0,
        "annualized_p20": p20,
        "annualized_p20_percent": p20 * 100.0,
        "annualized_p80": p80,
        "annualized_p80_percent": p80 * 100.0,
        "annualized_p90": p90,
        "annualized_p90_percent": p90 * 100.0,
        "annualized_p95": p95,
        "annualized_p95_percent": p95 * 100.0,
        "threshold_observations": count,
        "threshold_source": threshold_source,
        "threshold_version": threshold_version,
        "threshold_fallback_reason": fallback_reason,
        "alert_level": level,
        "notified_levels": "",
        "extreme": level,
        "spot_source": quote["spot_source"],
        "futures_source": quote["futures_source"],
        "checked_at": normalize_now(current).isoformat(),
    }


def candidate_to_realtime_row(candidate: dict, current: dt.datetime) -> dict:
    row = {key: candidate.get(key) for key in CSV_FIELDS}
    annualized = candidate.get("annualized_basis_pct")
    level = classify_basis_level(
        annualized,
        candidate["annualized_p10"],
        candidate["annualized_p20"],
        candidate["annualized_p80"],
        candidate["annualized_p90"],
        candidate.get("basis_pct"),
    )
    row["alert_level"] = level
    row["extreme"] = level
    row["notified_levels"] = ""
    row["checked_at"] = normalize_now(current).isoformat()
    return row


def quote_identity(row: dict) -> str:
    return f"{row['spot_quote_timestamp']}|{row['futures_quote_timestamp']}"


def universe_quote_identity(rows: Sequence[dict]) -> str:
    return "|".join(
        f"{row['symbol']}:{row['spot_quote_timestamp']}:{row['futures_quote_timestamp']}"
        for row in sorted(rows, key=lambda item: item["symbol"])
    )


def _ensure_csv_schema(path: Path, fields: Sequence[str]) -> None:
    if not path.exists() or path.stat().st_size == 0:
        return
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        reader = csv.DictReader(handle)
        if tuple(reader.fieldnames or ()) == tuple(fields):
            return
        rows = list(reader)
    with tempfile.NamedTemporaryFile("w", newline="", encoding="utf-8-sig", delete=False, dir=path.parent, suffix=".tmp") as handle:
        temporary = Path(handle.name)
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)
    os.replace(temporary, path)


def _append_rows(rows: Sequence[dict], path: Path, fields: Sequence[str]) -> None:
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _ensure_csv_schema(path, fields)
    write_header = not path.exists() or path.stat().st_size == 0
    with path.open("a", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        if write_header:
            writer.writeheader()
        writer.writerows(rows)
        handle.flush()
        os.fsync(handle.fileno())


def append_minute_row(row: dict, path: Path) -> None:
    _append_rows((row,), path, CSV_FIELDS)


def append_candidate_rows(rows: Sequence[dict], path: Path) -> None:
    _append_rows(rows, path, CANDIDATE_FIELDS)


ALERT_LABELS = {
    "deep_discount": "深度贴水",
    "extreme_discount": "极端贴水",
    "deep_premium": "深度升水",
    "extreme_premium": "极端升水",
}


def _alert_threshold_percent(row: dict) -> float:
    field = {
        "deep_discount": "annualized_p80_percent",
        "extreme_discount": "annualized_p90_percent",
        "deep_premium": "annualized_p20_percent",
        "extreme_premium": "annualized_p10_percent",
    }[row.get("alert_level") or row.get("extreme")]
    return float(row[field])


def _legacy_email_content(row: dict) -> tuple[str, str]:
    level = row.get("alert_level") or row["extreme"]
    direction = ALERT_LABELS[level]
    threshold = _alert_threshold_percent(row)
    subject = f"IH {direction}提醒：{row['symbol']} {row['annualized_basis_percent']:.2f}%"
    sample_label = "三年全部有效分钟样本" if row.get("threshold_source") == "minute_1m_all_valid" else "三年收盘样本（分钟数据未通过验收，安全回退）"
    body = (
        f"IH分钟监控进入{direction}区间。\n\n"
        f"行情时间：{row['quote_timestamp']}（北京时间）\n"
        f"合约：{row['symbol']}，到期日 {row['expiry']}，剩余 {row['dte']} 天\n"
        f"上证50：{row['spot_price']:.2f}\n"
        f"IH期货：{row['futures_price']:.2f}\n"
        f"原始贴水率：{row['basis_percent']:.2f}%\n"
        f"年化贴水率：{row['annualized_basis_percent']:.2f}%\n"
        f"本次阈值：{threshold:.2f}%（{sample_label}，P10={row['annualized_p10_percent']:.2f}%，"
        f"P20={row['annualized_p20_percent']:.2f}%，P80={row['annualized_p80_percent']:.2f}%，"
        f"P90={row['annualized_p90_percent']:.2f}%）\n\n"
        "同一次连续事件的深度和极端层级各提醒一次；回到P20—P80正常区间后重新布防。\n"
        "本提醒仅提供行情信息，不构成投资建议。"
    )
    return subject, body


def _email_content(row: dict, candidates: Sequence[dict] = ()) -> tuple[str, str]:
    level = row.get("alert_level") or row["extreme"]
    direction = ALERT_LABELS[level]
    threshold = _alert_threshold_percent(row)
    subject = f"IH {direction}提醒：{row['symbol']} {row['annualized_basis_percent']:.2f}%"
    sample_label = (
        "三年同期限同月份分钟样本"
        if row.get("threshold_source") == "minute_1m_dynamic_slot_month"
        else "三年同期限同月份收盘样本（分钟数据未通过验收，安全回退）"
    )
    comparisons = []
    for candidate in sorted((item for item in candidates if item.get("candidate_pool")), key=lambda item: item["dte"]):
        comparisons.append(
            f"- {candidate['symbol']}（{candidate['slot']}，持仓排名{candidate['liquidity_rank_after_front_exclusion']}）："
            f"毛年化{candidate['annualized_basis_percent']:.2f}%，净年化{candidate['net_annualized_basis_percent']:.2f}%"
        )
    comparison_text = "\n".join(comparisons) if comparisons else "- 无可用候选对比"
    body = (
        f"IH分钟监控进入{direction}区间。\n\n"
        f"行情时间：{row['quote_timestamp']}（北京时间）\n"
        f"推荐合约：{row['symbol']}（{row['slot']}），到期日 {row['expiry']}，剩余 {row['dte']} 天\n"
        f"选择原因：{row.get('selection_reason')}\n"
        f"上证50：{row['spot_price']:.2f}\n"
        f"IH期货：{row['futures_price']:.2f}\n"
        f"原始贴水率：{row['basis_percent']:.2f}%\n"
        f"毛年化贴水率：{row['annualized_basis_percent']:.2f}%\n"
        f"扣除单边1基点后的净年化：{row['net_annualized_basis_percent']:.2f}%\n"
        f"本次阈值：{threshold:.2f}%（{sample_label}，P10={row['annualized_p10_percent']:.2f}%，"
        f"P20={row['annualized_p20_percent']:.2f}%，P80={row['annualized_p80_percent']:.2f}%，"
        f"P90={row['annualized_p90_percent']:.2f}%；P5/P95仅保留研究参考）\n\n"
        f"候选比较：\n{comparison_text}\n\n"
        "同一次连续事件的深度和极端层级各提醒一次；合约推荐变化不会重置事件，"
        "回到P20—P80正常区间后重新布防。\n"
        "本提醒只提供行情信息，不构成投资建议。"
    )
    return subject, body


def _latest_payload(
    row: dict,
    state: dict,
    status: str = "ok",
    error: Optional[str] = None,
    candidates: Sequence[dict] = (),
    selection_state: Optional[dict] = None,
    threshold_book: Optional[ThresholdBook] = None,
) -> dict:
    payload = {
        "generated_at": beijing_now().isoformat(),
        "status": status,
        "error": error,
        **row,
        "alert": {
            "armed": bool(state.get("armed", True)),
            "episode_active": bool(state.get("episode_active", False)),
            "episode_side": state.get("episode_side"),
            "active_level": state.get("active_level", "normal"),
            "active_extreme": state.get("active_extreme", "normal"),
            "notified_levels": list(state.get("notified_levels") or []),
            "last_email_status": state.get("last_email_status", "not_required"),
            "last_notified_level": state.get("last_notified_level"),
            "last_notified_at": state.get("last_notified_at"),
        },
        "threshold": {
            "source": row.get("threshold_source", "daily_close_legacy"),
            "version": row.get("threshold_version", "daily_close_v1"),
            "fallback_reason": row.get("threshold_fallback_reason"),
            "observations": row.get("threshold_observations"),
        },
        "outputs": {
            "minutes_csv": MINUTES_CSV,
            "candidates_csv": CANDIDATES_CSV,
            "latest_json": LATEST_JSON,
            "alert_state_json": ALERT_STATE_JSON,
            "selection_state_json": SELECTION_STATE_JSON,
        },
    }
    if candidates:
        payload["candidates"] = list(candidates)
    if selection_state is not None:
        payload["selection"] = dict(selection_state)
    if threshold_book is not None:
        payload["threshold_book"] = threshold_summary(threshold_book)
    return payload


def _run_once_legacy(
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    now: Optional[dt.datetime] = None,
    thresholds=None,
    quote_fetcher: Callable[[str], dict] = fetch_realtime_pair,
    email_sender: Callable[[str, str, Sequence[Path]], None] = send_email,
) -> dict:
    current = normalize_now(now)
    symbol = select_live_symbol(current.date())
    quote = quote_fetcher(symbol)
    validate_quote_freshness(quote, current)
    active_thresholds = thresholds or load_thresholds(output_dir, current.date())
    row = make_realtime_row(quote, current, active_thresholds)
    state_path = output_dir / ALERT_STATE_JSON
    latest_path = output_dir / LATEST_JSON
    state = load_alert_state(state_path)
    latest_previous = _load_json(latest_path, {})
    duplicate = latest_previous.get("quote_identity") == quote_identity(row)
    if duplicate:
        should_notify = False
    else:
        state, should_notify = evaluate_alert_state(state, row["alert_level"], row["quote_timestamp"])
    if should_notify:
        load_smtp_config()
        subject, body = _legacy_email_content(row)
        try:
            email_sender(subject, body, ())
        except Exception as exc:
            state = mark_email_failed(state, exc)
        else:
            state = mark_email_sent(state, row, current)
            # Persist successful delivery before writing market-data outputs.
            # If a later disk write fails, the next poll must not resend the
            # same continuous-event email.
            _atomic_write_json(state, state_path)
    elif row["alert_level"] == "normal":
        state["last_email_status"] = "not_required"
        state["last_email_error"] = None
    row["notified_levels"] = ",".join(state.get("notified_levels") or [])
    if not duplicate:
        append_minute_row(row, output_dir / MINUTES_CSV)
    payload = _latest_payload(row, state)
    payload["quote_identity"] = quote_identity(row)
    payload["duplicate_quote"] = duplicate
    _atomic_write_json(state, state_path)
    _atomic_write_json(payload, latest_path)
    return payload


def run_once(
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    now: Optional[dt.datetime] = None,
    thresholds=None,
    universe_fetcher: Callable[[dt.datetime], Sequence[dict]] = fetch_realtime_universe,
    email_sender: Callable[[str, str, Sequence[Path]], None] = send_email,
    quote_fetcher: Optional[Callable[[str], dict]] = None,
) -> dict:
    # Retain a narrow compatibility path for callers/tests that explicitly
    # inject the old one-contract quote fetcher. The resident process never
    # uses this branch.
    if quote_fetcher is not None and not isinstance(thresholds, ThresholdBook):
        return _run_once_legacy(
            output_dir=output_dir,
            now=now,
            thresholds=thresholds,
            quote_fetcher=quote_fetcher,
            email_sender=email_sender,
        )

    current = normalize_now(now)
    active_thresholds = thresholds if isinstance(thresholds, ThresholdBook) else load_dynamic_thresholds(output_dir, current.date())
    quotes = list(universe_fetcher(current))
    validate_universe_freshness(quotes, current)
    candidates = make_candidate_rows(quotes, active_thresholds, current)
    identity = universe_quote_identity(candidates)

    latest_path = output_dir / LATEST_JSON
    state_path = output_dir / ALERT_STATE_JSON
    selection_path = output_dir / SELECTION_STATE_JSON
    latest_previous = _load_json(latest_path, {})
    duplicate = latest_previous.get("universe_quote_identity") == identity
    selection_state = load_selection_state(selection_path)
    selected_candidate, candidates, selection_state = select_candidate(candidates, selection_state, advance=not duplicate)
    selection_state.update(
        {
            "last_evaluated_quote_timestamp": selected_candidate["quote_timestamp"],
            "last_universe_quote_identity": identity,
            "updated_at": current.isoformat(),
        }
    )
    row = candidate_to_realtime_row(selected_candidate, current)
    alert_state = load_alert_state(state_path)
    if duplicate:
        should_notify = False
    else:
        alert_state, should_notify = evaluate_alert_state(alert_state, row["alert_level"], row["quote_timestamp"])

    if should_notify:
        load_smtp_config()
        subject, body = _email_content(row, candidates)
        try:
            email_sender(subject, body, ())
        except Exception as exc:
            alert_state = mark_email_failed(alert_state, exc)
        else:
            alert_state = mark_email_sent(alert_state, row, current)
            _atomic_write_json(alert_state, state_path)
    elif row["alert_level"] == "normal":
        alert_state["last_email_status"] = "not_required"
        alert_state["last_email_error"] = None
    row["notified_levels"] = ",".join(alert_state.get("notified_levels") or [])

    _atomic_write_json(selection_state, selection_path)
    if not duplicate:
        append_candidate_rows(candidates, output_dir / CANDIDATES_CSV)
        append_minute_row(row, output_dir / MINUTES_CSV)
    payload = _latest_payload(
        row,
        alert_state,
        candidates=candidates,
        selection_state=selection_state,
        threshold_book=active_thresholds,
    )
    payload["quote_identity"] = quote_identity(row)
    payload["universe_quote_identity"] = identity
    payload["duplicate_quote"] = duplicate
    _atomic_write_json(alert_state, state_path)
    _atomic_write_json(payload, latest_path)
    return payload


class SingleInstanceLock:
    def __init__(self, path: Path):
        self.path = path
        self.handle = None

    def acquire(self) -> bool:
        import msvcrt

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a+b")
        if self.path.stat().st_size == 0:
            self.handle.write(b"0")
            self.handle.flush()
        self.handle.seek(0)
        try:
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            self.handle.close()
            self.handle = None
            return False
        return True

    def release(self) -> None:
        if self.handle is None:
            return
        import msvcrt

        try:
            self.handle.seek(0)
            msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None

    def __enter__(self):
        if not self.acquire():
            return None
        return self

    def __exit__(self, exc_type, exc, traceback):
        self.release()


def _seconds_to_next_minute(current: dt.datetime) -> float:
    return max(1.0, POLL_INTERVAL_SECONDS - current.second - current.microsecond / 1_000_000.0)


def _write_daemon_status(output_dir: Path, status: str, current: dt.datetime, error: Optional[str] = None) -> None:
    path = output_dir / LATEST_JSON
    previous = _load_json(path, {})
    previous.update({"generated_at": current.isoformat(), "process_status": status})
    if error is not None:
        previous["process_error"] = error
    _atomic_write_json(previous, path)


def _log_event(output_dir: Path, current: dt.datetime, message: str) -> None:
    log_dir = output_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    path = log_dir / f"resident-{current:%Y-%m}.log"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(f"{current.isoformat()} {message}\n")


def _write_runtime_status(
    output_dir: Path,
    current: dt.datetime,
    process_status: str,
    phase: str,
    error: Optional[str] = None,
    thresholds=None,
) -> dict:
    latest = _load_json(output_dir / LATEST_JSON, {})
    if isinstance(thresholds, ThresholdBook):
        try:
            selected_band = thresholds.band(str(latest.get("slot")))
        except ValueError:
            selected_band = next(iter(thresholds.bands.values()))
        details = (
            selected_band.p5,
            selected_band.p10,
            selected_band.p20,
            selected_band.p80,
            selected_band.p90,
            selected_band.p95,
            thresholds.count,
            thresholds.source,
            thresholds.version,
            thresholds.fallback_reason,
        )
    else:
        details = _threshold_details(thresholds) if thresholds is not None else (None,) * 10
    payload = {
        "process_id": os.getpid(),
        "mode": "resident",
        "runtime_source": os.getenv("IH_BASIS_RUNTIME_SOURCE", "project"),
        "process_status": process_status,
        "phase": phase,
        "heartbeat_at": current.isoformat(),
        "last_processed_quote_at": latest.get("quote_timestamp"),
        "last_quote_identity": latest.get("quote_identity"),
        "last_error": error,
        "threshold_date": current.date().isoformat() if thresholds is not None else None,
        "annualized_p5": details[0],
        "annualized_p10": details[1],
        "annualized_p20": details[2],
        "annualized_p80": details[3],
        "annualized_p90": details[4],
        "annualized_p95": details[5],
        "threshold_observations": details[6],
        "threshold_source": details[7],
        "threshold_version": details[8],
        "threshold_fallback_reason": details[9],
        "selection_method": SELECTION_METHOD,
        "selected_symbol": latest.get("symbol"),
        "selection_reason": latest.get("selection_reason"),
    }
    _atomic_write_json(payload, output_dir / RUNTIME_STATUS_JSON)
    return payload


def monitor_is_running(output_dir: Path = DEFAULT_OUTPUT_DIR) -> bool:
    lock_path = output_dir / LOCK_FILE
    if not lock_path.is_file():
        return False
    probe = SingleInstanceLock(lock_path)
    acquired = probe.acquire()
    if acquired:
        probe.release()
        return False
    return True


def get_realtime_status(output_dir: Path = DEFAULT_OUTPUT_DIR) -> dict:
    runtime = _load_json(output_dir / RUNTIME_STATUS_JSON, {})
    latest = _load_json(output_dir / LATEST_JSON, {})
    return {
        "process_running": monitor_is_running(output_dir),
        "runtime_source": runtime.get("runtime_source"),
        "process_status": runtime.get("process_status"),
        "phase": runtime.get("phase"),
        "heartbeat_at": runtime.get("heartbeat_at"),
        "last_processed_quote_at": runtime.get("last_processed_quote_at"),
        "last_error": runtime.get("last_error"),
        "threshold_source": runtime.get("threshold_source"),
        "threshold_version": runtime.get("threshold_version"),
        "threshold_fallback_reason": runtime.get("threshold_fallback_reason"),
        "threshold_observations": runtime.get("threshold_observations"),
        "symbol": latest.get("symbol"),
        "slot": latest.get("slot"),
        "selection_method": runtime.get("selection_method") or (latest.get("selection") or {}).get("method"),
        "selection_reason": latest.get("selection_reason") or (latest.get("selection") or {}).get("selection_reason"),
        "basis_percent": latest.get("basis_percent"),
        "annualized_basis_percent": latest.get("annualized_basis_percent"),
        "net_annualized_basis_percent": latest.get("net_annualized_basis_percent"),
        "alert_level": latest.get("alert_level") or latest.get("extreme"),
        "extreme": latest.get("extreme"),
        "notified_levels": (latest.get("alert") or {}).get("notified_levels", []),
        "email_status": (latest.get("alert") or {}).get("last_email_status"),
        "runtime_status_file": str(output_dir / RUNTIME_STATUS_JSON),
    }


def request_resident_stop(output_dir: Path = DEFAULT_OUTPUT_DIR) -> dict:
    if not monitor_is_running(output_dir):
        return {"status": "not_running", **get_realtime_status(output_dir)}
    _atomic_write_json({"requested_at": beijing_now().isoformat()}, output_dir / STOP_FILE)
    return {"status": "stop_requested", **get_realtime_status(output_dir)}


def run_resident(
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    now_provider: Callable[[], dt.datetime] = beijing_now,
    sleep: Callable[[float], None] = time.sleep,
    max_iterations: Optional[int] = None,
) -> dict:
    lock = SingleInstanceLock(output_dir / LOCK_FILE)
    if not lock.acquire():
        return {"status": "already_running"}
    stop_path = output_dir / STOP_FILE
    pid_path = output_dir / PID_JSON
    if stop_path.exists():
        stop_path.unlink()
    initial = normalize_now(now_provider())
    _atomic_write_json({"process_id": os.getpid(), "started_at": initial.isoformat(), "mode": "resident"}, pid_path)
    # Migrate persistent state immediately on process start, even when the
    # market is closed, without clearing any successfully delivered tier.
    _atomic_write_json(load_alert_state(output_dir / ALERT_STATE_JSON), output_dir / ALERT_STATE_JSON)
    _atomic_write_json(load_selection_state(output_dir / SELECTION_STATE_JSON), output_dir / SELECTION_STATE_JSON)
    _log_event(output_dir, initial, f"resident started pid={os.getpid()}")
    active_date: Optional[dt.date] = initial.date()
    thresholds = None
    successful_quotes = 0
    last_error = None
    previous_logged_error = None
    iterations = 0
    final_status = "stopped"
    current = initial
    try:
        thresholds = load_dynamic_thresholds(output_dir, initial.date())
        _log_event(
            output_dir,
            initial,
            f"dynamic thresholds refreshed source={thresholds.source} "
            f"version={thresholds.version} count={thresholds.count} "
            f"slots={','.join(sorted(thresholds.bands))}",
        )
    except Exception as exc:
        last_error = str(exc)
    try:
        while True:
            current = normalize_now(now_provider())
            if stop_path.exists():
                final_status = "stop_requested"
                _write_runtime_status(output_dir, current, "stopping", "stop_requested", last_error, thresholds)
                break
            if current.date() != active_date:
                active_date = current.date()
                thresholds = None
                last_error = None
                previous_logged_error = None

            phase = market_phase(current)
            clock = current.time().replace(tzinfo=None)
            process_status = "waiting"
            runtime_phase = phase

            if current.weekday() >= 5:
                runtime_phase = "weekend"
            else:
                should_prepare = phase in ("morning", "afternoon") or (
                    phase == "premarket" and clock >= dt.time(9, 20)
                )
                if should_prepare and thresholds is None:
                    try:
                        thresholds = load_dynamic_thresholds(output_dir, current.date())
                        _log_event(
                            output_dir,
                            current,
                            f"dynamic thresholds refreshed source={thresholds.source} "
                            f"version={thresholds.version} count={thresholds.count} "
                            f"slots={','.join(sorted(thresholds.bands))}",
                        )
                        last_error = None
                    except Exception as exc:
                        last_error = str(exc)
                        runtime_phase = "threshold_error"

                if phase in ("morning", "afternoon") and thresholds is not None:
                    process_status = "monitoring"
                    try:
                        latest = run_once(output_dir=output_dir, now=current, thresholds=thresholds)
                        successful_quotes += 1
                        last_error = None
                        if is_final_close_row(latest):
                            upsert_daily_close(latest, output_dir / DAILY_CLOSES_CSV)
                    except StaleQuoteError as exc:
                        last_error = str(exc)
                        runtime_phase = "stale_quote"
                        if clock >= dt.time(9, 40) and exc.quote_date and exc.quote_date < current.date():
                            # A previous-date quote may mean a true holiday or
                            # a delayed/outage-prone data source. Keep polling
                            # so a late recovery cannot suppress the full day.
                            runtime_phase = "suspected_non_trading_day"
                    except Exception as exc:
                        last_error = str(exc)
                        runtime_phase = "retrying_after_error"

            if last_error and last_error != previous_logged_error:
                _log_event(output_dir, current, f"error: {last_error}")
                previous_logged_error = last_error
            elif last_error is None:
                previous_logged_error = None
            _write_runtime_status(output_dir, current, process_status, runtime_phase, last_error, thresholds)
            iterations += 1
            if max_iterations is not None and iterations >= max_iterations:
                final_status = "iteration_limit"
                break
            sleep(min(_seconds_to_next_minute(current), 60.0))
    finally:
        final = current
        _write_runtime_status(output_dir, final, "stopped", final_status, last_error, thresholds)
        _log_event(output_dir, final, f"resident stopped reason={final_status}")
        if pid_path.exists():
            pid_path.unlink()
        if stop_path.exists():
            stop_path.unlink()
        lock.release()
    return {"status": final_status, "successful_quotes": successful_quotes, "last_error": last_error}


def run_daemon(
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    now_provider: Callable[[], dt.datetime] = beijing_now,
    sleep: Callable[[float], None] = time.sleep,
) -> dict:
    lock = SingleInstanceLock(output_dir / LOCK_FILE)
    if not lock.acquire():
        return {"status": "already_running"}
    successful_quotes = 0
    last_error = None
    try:
        initial = normalize_now(now_provider())
        if initial.weekday() >= 5 or initial.time().replace(tzinfo=None) > dt.time(15, 1):
            _write_daemon_status(output_dir, "closed", initial)
            return {"status": "closed", "successful_quotes": 0}
        thresholds = load_dynamic_thresholds(output_dir, initial.date())
        _write_daemon_status(output_dir, "running", initial)
        while True:
            current = normalize_now(now_provider())
            phase = market_phase(current)
            if phase == "closed":
                break
            if phase in ("premarket", "lunch", "closing"):
                _write_daemon_status(output_dir, f"waiting_{phase}", current)
                sleep(min(_seconds_to_next_minute(current), 60.0))
                continue
            try:
                run_once(output_dir=output_dir, now=current, thresholds=thresholds)
                successful_quotes += 1
                last_error = None
            except StaleQuoteError as exc:
                last_error = str(exc)
                stale_status = "stale_quote"
                if current.time().replace(tzinfo=None) >= dt.time(9, 40) and exc.quote_date and exc.quote_date < current.date():
                    # This is only a provisional holiday signal. A delayed
                    # quote source can recover later in the same session, so
                    # the single-day runner must keep polling just like the
                    # resident runner.
                    stale_status = "suspected_non_trading_day"
                _write_daemon_status(output_dir, stale_status, current, last_error)
            except Exception as exc:
                last_error = str(exc)
                _write_daemon_status(output_dir, "retrying_after_error", current, last_error)
            sleep(_seconds_to_next_minute(current))
        final = normalize_now(now_provider())
        _write_daemon_status(output_dir, "finished", final, last_error)
        return {"status": "finished", "successful_quotes": successful_quotes, "last_error": last_error}
    finally:
        lock.release()
