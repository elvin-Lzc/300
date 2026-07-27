from __future__ import annotations

import csv
import datetime as dt
import json
import math
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional, Sequence

from .core import SLOTS, percentile
from .curve import HISTORY_CSV, annualized_basis_rate, basis_rate, expiry_for_symbol, third_friday


SELECTION_SCHEMA_VERSION = 2
SELECTION_METHOD = "exclude_front_top2_oi_guarded_far_p80_v2"
LEGACY_SELECTION_METHOD = "exclude_front_top2_oi_guarded_far_v1"
SELECTION_STATE_JSON = "ih_realtime_selection_state.json"
CANDIDATES_CSV = "ih_realtime_contract_candidates.csv"
DYNAMIC_MINUTE_HISTORY_CSV = "ih_dynamic_contract_minutes_3y.csv"
DYNAMIC_THRESHOLD_SCHEMA_VERSION = 2
DYNAMIC_THRESHOLD_VERSION = "dynamic_slot_month_1m_v3"
DYNAMIC_THRESHOLD_SOURCE = "minute_1m_dynamic_slot_month"
DAILY_THRESHOLD_SOURCE = "daily_close_fallback_dynamic_contract"
DAILY_THRESHOLD_VERSION = "daily_dynamic_slot_month_safe_envelope_v3"
ONE_SIDE_COST_BPS = 1.0
FAR_ADVANTAGE_THRESHOLD = 0.01
CONFIRMATION_MINUTES = 5
MIN_DAILY_OBSERVATIONS = 40
MIN_MINUTE_OBSERVATIONS = 5_000


@dataclass(frozen=True)
class ThresholdBand:
    slot: str
    calendar_month: int
    p5: float
    p90: float
    p95: float
    count: int
    source: str
    version: str
    fallback_reason: Optional[str] = None
    p10: Optional[float] = None
    p20: Optional[float] = None
    p80: Optional[float] = None

    def __post_init__(self) -> None:
        # Preserve compatibility with older callers that only supplied
        # P5/P90/P95 while making the new bands available everywhere.
        if self.p10 is None:
            object.__setattr__(self, "p10", self.p5)
        if self.p20 is None:
            object.__setattr__(self, "p20", self.p5)
        if self.p80 is None:
            object.__setattr__(self, "p80", self.p90)


class ThresholdBook:
    def __init__(self, bands: dict[str, ThresholdBand], source: str, version: str, fallback_reason: Optional[str] = None):
        self.bands = dict(bands)
        self.source = source
        self.version = version
        self.fallback_reason = fallback_reason

    @property
    def count(self) -> int:
        return sum(band.count for band in self.bands.values())

    def band(self, slot: str) -> ThresholdBand:
        if slot not in self.bands:
            raise ValueError(f"No threshold band for slot {slot}")
        return self.bands[slot]


def _add_months(year: int, month: int, count: int = 1) -> tuple[int, int]:
    total = year * 12 + month - 1 + count
    return total // 12, total % 12 + 1


def listed_contract_symbols(date_value: dt.date) -> list[str]:
    year, month = date_value.year, date_value.month
    if date_value > third_friday(year, month):
        year, month = _add_months(year, month)
    months = [(year, month), _add_months(year, month)]
    cursor_year, cursor_month = months[-1]
    while len(months) < 4:
        cursor_year, cursor_month = _add_months(cursor_year, cursor_month)
        if cursor_month in (3, 6, 9, 12):
            months.append((cursor_year, cursor_month))
    return [f"IH{item_year % 100:02d}{item_month:02d}" for item_year, item_month in months]


def listed_contract_universe_options(date_value: dt.date) -> list[tuple[str, ...]]:
    """Return possible actual universes around a holiday-shifted expiry."""
    post_roll = tuple(listed_contract_symbols(date_value))
    expected_expiry = third_friday(date_value.year, date_value.month)
    if date_value <= expected_expiry:
        return [post_roll]
    pre_roll = tuple(listed_contract_symbols(expected_expiry))
    return [pre_roll, post_roll] if pre_roll != post_roll else [post_roll]


def listed_contract_symbol_candidates(date_value: dt.date) -> list[str]:
    """Return the live post-roll universe plus the still-listed pre-roll front.

    The contractual third Friday can be a holiday, in which case the expiring
    contract remains listed until the next trading day. Querying both possible
    universes lets current-date quotes identify the actual four contracts
    without embedding a brittle annual holiday table.
    """
    symbols = {symbol for option in listed_contract_universe_options(date_value) for symbol in option}
    return sorted(symbols, key=lambda symbol: (expiry_for_symbol(symbol), symbol))


def assign_contract_slots(quotes: Sequence[dict]) -> list[dict]:
    ordered = sorted(
        (dict(quote) for quote in quotes),
        key=lambda quote: (expiry_for_symbol(quote["symbol"]), quote["symbol"]),
    )
    for index, quote in enumerate(ordered):
        quote["expiry"] = expiry_for_symbol(quote["symbol"])
        quote["slot"] = SLOTS[index] if index < len(SLOTS) else "other"
    return ordered


def _read_csv(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open("r", newline="", encoding="utf-8-sig") as handle:
        return list(csv.DictReader(handle))


def _window_start(observation_date: dt.date) -> dt.date:
    try:
        return observation_date.replace(year=observation_date.year - 3)
    except ValueError:
        return observation_date.replace(year=observation_date.year - 3, day=28)


def _bands_from_values(
    values_by_slot: dict[str, list[float]],
    observation_month: int,
    source: str,
    version: str,
    minimum: int,
    fallback_reason: Optional[str] = None,
) -> ThresholdBook:
    bands: dict[str, ThresholdBand] = {}
    for slot in SLOTS[1:]:
        values = values_by_slot.get(slot, [])
        if len(values) < minimum:
            raise ValueError(f"only {len(values)} {source} observations for {slot}/{observation_month}; need {minimum}")
        bands[slot] = ThresholdBand(
            slot=slot,
            calendar_month=observation_month,
            p5=percentile(values, 0.05),
            p10=percentile(values, 0.10),
            p20=percentile(values, 0.20),
            p80=percentile(values, 0.80),
            p90=percentile(values, 0.90),
            p95=percentile(values, 0.95),
            count=len(values),
            source=source,
            version=version,
            fallback_reason=fallback_reason,
        )
    return ThresholdBook(bands, source, version, fallback_reason)


def _daily_threshold_book(output_dir: Path, observation_date: dt.date, fallback_reason: Optional[str]) -> ThresholdBook:
    start = _window_start(observation_date)
    rolling_values: dict[str, dict[tuple[str, str], float]] = {slot: {} for slot in SLOTS[1:]}
    full_values: dict[str, dict[tuple[str, str], float]] = {slot: {} for slot in SLOTS[1:]}
    for raw in _read_csv(output_dir / HISTORY_CSV):
        try:
            date_value = dt.date.fromisoformat(raw["date"])
            slot = raw["slot"]
            value = float(raw["annualized_basis_pct"])
            symbol = raw["symbol"]
        except (KeyError, TypeError, ValueError):
            continue
        if slot not in full_values or date_value >= observation_date or date_value.month != observation_date.month or not math.isfinite(value):
            continue
        key = (date_value.isoformat(), symbol)
        full_values[slot][key] = value
        if start <= date_value:
            rolling_values[slot][key] = value

    # Research history wins on overlap. Locally collected candidate closes only
    # extend dates not present in the research file.
    local_last: dict[tuple[str, str], dict] = {}
    for raw in _read_csv(output_dir / CANDIDATES_CSV):
        try:
            date_value = dt.date.fromisoformat(raw["date"])
            slot = raw["slot"]
            timestamp = dt.datetime.fromisoformat(raw["quote_timestamp"])
            value = float(raw["annualized_basis_pct"])
            symbol = raw["symbol"]
        except (KeyError, TypeError, ValueError):
            continue
        if slot not in full_values or date_value >= observation_date or date_value.month != observation_date.month:
            continue
        key = (date_value.isoformat(), symbol)
        previous = local_last.get(key)
        if previous is None or timestamp > previous["timestamp"]:
            local_last[key] = {"timestamp": timestamp, "slot": slot, "value": value}
    for key, item in local_last.items():
        full_values[item["slot"]].setdefault(key, item["value"])
        if start <= dt.date.fromisoformat(key[0]):
            rolling_values[item["slot"]].setdefault(key, item["value"])

    # Daily closes are a temporary safety fallback, not the target minute
    # distribution. Keep the rolling-three-year centre, while requiring the
    # tails to be at least as extreme as the same-month full-history tails.
    # This avoids loosening alerts merely because a seasonal fallback sample
    # contains only roughly 60 observations. Accepted minute history uses the
    # exact rolling-three-year distribution without this envelope.
    bands: dict[str, ThresholdBand] = {}
    for slot in SLOTS[1:]:
        rolling = list(rolling_values[slot].values())
        full = list(full_values[slot].values())
        if len(rolling) < MIN_DAILY_OBSERVATIONS:
            raise ValueError(
                f"only {len(rolling)} {DAILY_THRESHOLD_SOURCE} observations for "
                f"{slot}/{observation_date.month}; need {MIN_DAILY_OBSERVATIONS}"
            )
        bands[slot] = ThresholdBand(
            slot=slot,
            calendar_month=observation_date.month,
            p5=min(percentile(rolling, 0.05), percentile(full, 0.05)),
            p10=min(percentile(rolling, 0.10), percentile(full, 0.10)),
            p20=min(percentile(rolling, 0.20), percentile(full, 0.20)),
            p80=max(percentile(rolling, 0.80), percentile(full, 0.80)),
            p90=max(percentile(rolling, 0.90), percentile(full, 0.90)),
            p95=max(percentile(rolling, 0.95), percentile(full, 0.95)),
            count=len(rolling),
            source=DAILY_THRESHOLD_SOURCE,
            version=DAILY_THRESHOLD_VERSION,
            fallback_reason=fallback_reason,
        )
    return ThresholdBook(bands, DAILY_THRESHOLD_SOURCE, DAILY_THRESHOLD_VERSION, fallback_reason)


def _minute_threshold_book(output_dir: Path, observation_date: dt.date) -> ThresholdBook:
    metadata_path = output_dir / "ih_minute_thresholds.json"
    history_path = output_dir / DYNAMIC_MINUTE_HISTORY_CSV
    if not metadata_path.exists() or not history_path.exists():
        raise ValueError("validated dynamic historical minute data is not installed")
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    if metadata.get("schema_version") != DYNAMIC_THRESHOLD_SCHEMA_VERSION or metadata.get("status") != "accepted":
        raise ValueError("dynamic historical minute data has not passed acceptance")
    start = _window_start(observation_date)
    values: dict[str, dict[tuple[str, str], float]] = {slot: {} for slot in SLOTS[1:]}
    for path, provider_wins in ((history_path, True), (output_dir / CANDIDATES_CSV, False)):
        for raw in _read_csv(path):
            try:
                date_value = dt.date.fromisoformat(raw["date"])
                slot = raw["slot"]
                timestamp = dt.datetime.fromisoformat(raw["quote_timestamp"] if "quote_timestamp" in raw else raw["timestamp"])
                symbol = raw["symbol"]
                value = float(raw["annualized_basis_pct"])
            except (KeyError, TypeError, ValueError):
                continue
            if slot not in values or not (start <= date_value < observation_date) or date_value.month != observation_date.month:
                continue
            if not math.isfinite(value):
                continue
            key = (timestamp.isoformat(), symbol)
            if provider_wins:
                values[slot][key] = value
            else:
                values[slot].setdefault(key, value)
    clean = {slot: list(items.values()) for slot, items in values.items()}
    return _bands_from_values(
        clean,
        observation_date.month,
        DYNAMIC_THRESHOLD_SOURCE,
        str(metadata.get("threshold_version") or DYNAMIC_THRESHOLD_VERSION),
        MIN_MINUTE_OBSERVATIONS,
    )


def load_dynamic_thresholds(output_dir: Path, observation_date: dt.date) -> ThresholdBook:
    try:
        return _minute_threshold_book(output_dir, observation_date)
    except Exception as exc:
        return _daily_threshold_book(output_dir, observation_date, str(exc))


def default_selection_state() -> dict:
    return {
        "schema_version": SELECTION_SCHEMA_VERSION,
        "method": SELECTION_METHOD,
        "mode": "default",
        "selected_symbol": None,
        "entry_count": 0,
        "exit_count": 0,
    }


def migrate_selection_state(value: dict) -> dict:
    if value.get("schema_version") == SELECTION_SCHEMA_VERSION and value.get("method") == SELECTION_METHOD:
        state = default_selection_state()
        state.update(value)
        return state
    if value.get("schema_version") == 1 and value.get("method") == LEGACY_SELECTION_METHOD:
        state = default_selection_state()
        if value.get("mode") in ("default", "far_override"):
            state["mode"] = value["mode"]
        for key in ("selected_symbol", "default_symbol", "farther_symbol"):
            if value.get(key):
                state[key] = value[key]
        # Confirmation counts used the old P95 entry rule and must never be
        # carried into the new P80 rule.
        state["entry_count"] = 0
        state["exit_count"] = 0
        state["migration_source"] = LEGACY_SELECTION_METHOD
        return state
    return default_selection_state()


def classify_basis_level(
    annualized: Optional[float],
    p10: float,
    p20: float,
    p80: float,
    p90: float,
    raw_basis: Optional[float] = None,
) -> str:
    if annualized is None or not math.isfinite(float(annualized)):
        return "unavailable"
    value = float(annualized)
    direction = value if raw_basis is None else float(raw_basis)
    if not math.isfinite(direction):
        return "unavailable"
    if direction > 0:
        if value >= float(p90):
            return "extreme_discount"
        if value >= float(p80):
            return "deep_discount"
    elif direction < 0:
        if value <= float(p10):
            return "extreme_premium"
        if value <= float(p20):
            return "deep_premium"
    return "normal"


def make_candidate_rows(quotes: Sequence[dict], thresholds: ThresholdBook, current: dt.datetime) -> list[dict]:
    assigned = assign_contract_slots(quotes)
    ranked = sorted(
        assigned[1:],
        key=lambda quote: (float(quote.get("open_interest") or 0), float(quote.get("volume") or 0)),
        reverse=True,
    )
    rank_by_symbol = {quote["symbol"]: index for index, quote in enumerate(ranked, 1)}
    top_two = set(rank_by_symbol)
    top_two = {symbol for symbol, rank in rank_by_symbol.items() if rank <= 2}
    output = []
    for quote in assigned:
        expiry = quote["expiry"]
        dte = (expiry - quote["date"]).days
        quote_timestamp = quote.get("quote_timestamp") or max(
            str(quote["spot_quote_timestamp"]), str(quote["futures_quote_timestamp"])
        )
        rate = basis_rate(float(quote["spot_price"]), float(quote["futures_price"]))
        annualized = annualized_basis_rate(rate, dte)
        net_rate = rate - 2.0 * ONE_SIDE_COST_BPS / 10_000.0
        net_annualized = annualized_basis_rate(net_rate, dte)
        band = thresholds.band(quote["slot"]) if quote["slot"] != "front" else None
        alert_level = (
            classify_basis_level(annualized, band.p10, band.p20, band.p80, band.p90, rate)
            if band is not None
            else "unavailable"
        )
        eligible = bool(
            quote["slot"] != "front"
            and dte >= 5
            and float(quote.get("open_interest") or 0) > 0
            and quote["symbol"] in top_two
        )
        output.append(
            {
                **quote,
                "quote_timestamp": quote_timestamp,
                "date": quote["date"].isoformat(),
                "spot_time": quote["spot_time"].isoformat() if hasattr(quote.get("spot_time"), "isoformat") else quote.get("spot_time"),
                "futures_time": quote["futures_time"].isoformat() if hasattr(quote.get("futures_time"), "isoformat") else quote.get("futures_time"),
                "expiry": expiry.isoformat(),
                "dte": dte,
                "calendar_month": quote["date"].month,
                "basis_pct": rate,
                "basis_percent": rate * 100.0,
                "annualized_basis_pct": annualized,
                "annualized_basis_percent": annualized * 100.0 if annualized is not None else None,
                "net_annualized_basis_pct": net_annualized,
                "net_annualized_basis_percent": net_annualized * 100.0 if net_annualized is not None else None,
                "annualized_p5": band.p5 if band is not None else None,
                "annualized_p10": band.p10 if band is not None else None,
                "annualized_p20": band.p20 if band is not None else None,
                "annualized_p80": band.p80 if band is not None else None,
                "annualized_p90": band.p90 if band is not None else None,
                "annualized_p95": band.p95 if band is not None else None,
                "annualized_p5_percent": band.p5 * 100.0 if band is not None else None,
                "annualized_p10_percent": band.p10 * 100.0 if band is not None else None,
                "annualized_p20_percent": band.p20 * 100.0 if band is not None else None,
                "annualized_p80_percent": band.p80 * 100.0 if band is not None else None,
                "annualized_p90_percent": band.p90 * 100.0 if band is not None else None,
                "annualized_p95_percent": band.p95 * 100.0 if band is not None else None,
                "threshold_observations": band.count if band is not None else None,
                "threshold_source": band.source if band is not None else thresholds.source,
                "threshold_version": band.version if band is not None else thresholds.version,
                "threshold_fallback_reason": band.fallback_reason if band is not None else thresholds.fallback_reason,
                "liquidity_rank_after_front_exclusion": rank_by_symbol.get(quote["symbol"]),
                "excluded_front": quote["slot"] == "front",
                "eligible": eligible,
                "candidate_pool": eligible,
                "selected": False,
                "selection_reason": "excluded_front" if quote["slot"] == "front" else "outside_top2_open_interest" if not eligible else None,
                "checked_at": current.isoformat(),
                "alert_level": alert_level,
                "extreme": alert_level,
            }
        )
    return output


def select_candidate(rows: Sequence[dict], prior_state: dict, advance: bool = True) -> tuple[dict, list[dict], dict]:
    state = migrate_selection_state(prior_state)
    eligible = sorted((dict(row) for row in rows if row.get("eligible")), key=lambda row: (row["dte"], row["symbol"]))
    if not eligible:
        raise ValueError("No eligible non-front IH contracts")
    default = eligible[0]
    farther = eligible[-1] if len(eligible) >= 2 else None
    previous_far = state.get("mode") == "far_override" and state.get("selected_symbol")

    if previous_far and any(row["symbol"] == previous_far for row in eligible):
        selected = next(row for row in eligible if row["symbol"] == previous_far)
        advantage = float(selected["net_annualized_basis_pct"]) - float(default["net_annualized_basis_pct"])
        if advance:
            state["exit_count"] = state.get("exit_count", 0) + 1 if advantage < FAR_ADVANTAGE_THRESHOLD else 0
        if state.get("exit_count", 0) >= CONFIRMATION_MINUTES:
            selected = default
            state.update(mode="default", selected_symbol=default["symbol"], exit_count=0, entry_count=0)
            reason = "switchback_advantage_below_1pp"
        else:
            reason = "far_override_holding" if advantage >= FAR_ADVANTAGE_THRESHOLD else f"switchback_pending_{state.get('exit_count', 0)}_of_{CONFIRMATION_MINUTES}"
    else:
        selected = default
        advantage = None
        condition = False
        if farther is not None and farther["symbol"] != default["symbol"]:
            advantage = float(farther["net_annualized_basis_pct"]) - float(default["net_annualized_basis_pct"])
            condition = bool(
                float(farther["annualized_basis_pct"]) >= float(farther["annualized_p80"])
                and advantage >= FAR_ADVANTAGE_THRESHOLD
            )
        if advance:
            state["entry_count"] = state.get("entry_count", 0) + 1 if condition else 0
        if condition and state.get("entry_count", 0) >= CONFIRMATION_MINUTES:
            selected = farther
            state.update(mode="far_override", selected_symbol=farther["symbol"], entry_count=0, exit_count=0)
            reason = "far_override_p80_and_net_advantage"
        elif condition:
            reason = f"far_override_pending_{state.get('entry_count', 0)}_of_{CONFIRMATION_MINUTES}"
        else:
            state.update(mode="default", selected_symbol=default["symbol"], entry_count=0, exit_count=0)
            reason = "default_nearer_top2"

    state.update(
        {
            "schema_version": SELECTION_SCHEMA_VERSION,
            "method": SELECTION_METHOD,
            "selected_symbol": selected["symbol"],
            "default_symbol": default["symbol"],
            "farther_symbol": farther["symbol"] if farther else None,
            "net_advantage": advantage,
            "selection_reason": reason,
        }
    )
    updated_rows = []
    for row in rows:
        item = dict(row)
        item["selected"] = item["symbol"] == selected["symbol"]
        if item["selected"]:
            item["selection_reason"] = reason
        item["entry_confirmation_count"] = state.get("entry_count", 0)
        item["exit_confirmation_count"] = state.get("exit_count", 0)
        updated_rows.append(item)
    selected_row = next(row for row in updated_rows if row["selected"])
    return selected_row, updated_rows, state


def threshold_summary(book: ThresholdBook) -> dict:
    return {
        "source": book.source,
        "version": book.version,
        "fallback_reason": book.fallback_reason,
        "observations": book.count,
        "bands": {
            slot: {
                "calendar_month": band.calendar_month,
                "p5": band.p5,
                "p10": band.p10,
                "p20": band.p20,
                "p80": band.p80,
                "p90": band.p90,
                "p95": band.p95,
                "count": band.count,
            }
            for slot, band in book.bands.items()
        },
    }


def replay_daily_selection(
    history_rows: Sequence[dict],
    cost_bps_values: Sequence[float] = (0.0, 1.0, 2.0),
    minimum_history: int = MIN_DAILY_OBSERVATIONS,
) -> dict:
    """Walk completed daily rows with prior-only role/month thresholds.

    Five confirmations here mean five completed daily observations. This is a
    conservative offline proxy used to audit leakage and cost sensitivity; it
    does not replace the live five-minute state machine.
    """
    prepared = []
    for raw in history_rows:
        try:
            item = dict(raw)
            item["date_value"] = raw["date"] if isinstance(raw["date"], dt.date) else dt.date.fromisoformat(raw["date"])
            item["dte"] = int(float(raw["dte"]))
            item["basis_pct"] = float(raw["basis_pct"])
            item["annualized_basis_pct"] = float(raw["annualized_basis_pct"])
            item["open_interest"] = float(raw.get("open_interest") or 0)
            item["volume"] = float(raw.get("volume") or 0)
            if item["slot"] not in SLOTS or item["dte"] < 5 or not math.isfinite(item["annualized_basis_pct"]):
                continue
            prepared.append(item)
        except (KeyError, TypeError, ValueError):
            continue
    prepared.sort(key=lambda row: (row["date_value"], row["symbol"]))
    by_date: dict[dt.date, list[dict]] = {}
    for row in prepared:
        by_date.setdefault(row["date_value"], []).append(row)

    scenarios = {}
    for cost_bps in cost_bps_values:
        state = default_selection_state()
        previous_symbol = None
        switches = 0
        far_entries = 0
        far_days = 0
        evaluated = 0
        skipped_history = 0
        selected_counts: dict[str, int] = {}
        for observation_date in sorted(by_date):
            start = _window_start(observation_date)
            day_rows = by_date[observation_date]
            non_front = [row for row in day_rows if row["slot"] != "front" and row["open_interest"] > 0]
            ranked = sorted(non_front, key=lambda row: (row["open_interest"], row["volume"]), reverse=True)
            top_two = ranked[:2]
            if len(top_two) < 2:
                continue
            candidates = []
            ready = True
            for rank, raw in enumerate(top_two, 1):
                prior = [
                    row["annualized_basis_pct"]
                    for row in prepared
                    if row["slot"] == raw["slot"]
                    and start <= row["date_value"] < observation_date
                    and row["date_value"].month == observation_date.month
                ]
                if len(prior) < minimum_history:
                    ready = False
                    break
                net_rate = raw["basis_pct"] - 2.0 * float(cost_bps) / 10_000.0
                candidates.append(
                    {
                        **raw,
                        "eligible": True,
                        "liquidity_rank_after_front_exclusion": rank,
                        "net_annualized_basis_pct": annualized_basis_rate(net_rate, raw["dte"]),
                        "annualized_p5": percentile(prior, 0.05),
                        "annualized_p10": percentile(prior, 0.10),
                        "annualized_p20": percentile(prior, 0.20),
                        "annualized_p80": percentile(prior, 0.80),
                        "annualized_p90": percentile(prior, 0.90),
                        "annualized_p95": percentile(prior, 0.95),
                    }
                )
            if not ready:
                skipped_history += 1
                continue
            before_mode = state.get("mode")
            selected, _rows, state = select_candidate(candidates, state, advance=True)
            evaluated += 1
            if previous_symbol is not None and selected["symbol"] != previous_symbol:
                switches += 1
            if before_mode != "far_override" and state.get("mode") == "far_override":
                far_entries += 1
            if state.get("mode") == "far_override":
                far_days += 1
            previous_symbol = selected["symbol"]
            selected_counts[selected["slot"]] = selected_counts.get(selected["slot"], 0) + 1
        scenarios[f"{float(cost_bps):g}bp"] = {
            "evaluated_days": evaluated,
            "skipped_for_history": skipped_history,
            "contract_switches": switches,
            "far_override_entries": far_entries,
            "far_override_days": far_days,
            "selected_role_days": selected_counts,
        }
    return {
        "method": "expanding_prior_only_same_role_same_calendar_month_daily_proxy_p80_far_entry",
        "confirmation_unit": "completed_daily_observation",
        "live_confirmation_unit": "valid_minute",
        "cost_scenarios": scenarios,
    }
