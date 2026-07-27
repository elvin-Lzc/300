from __future__ import annotations

import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ih_basis.curve import BEIJING_TZ
from ih_basis.dynamic_selection import (
    DAILY_THRESHOLD_SOURCE,
    DAILY_THRESHOLD_VERSION,
    ThresholdBand,
    ThresholdBook,
    default_selection_state,
    listed_contract_symbol_candidates,
    listed_contract_symbols,
    load_dynamic_thresholds,
    make_candidate_rows,
    migrate_selection_state,
    replay_daily_selection,
    select_candidate,
)


TEST_ROOT = Path(tempfile.gettempdir()) / f"monitor-ih-basis-realtime-dynamic-tests-{os.getpid()}"


def tearDownModule() -> None:
    shutil.rmtree(TEST_ROOT, ignore_errors=True)


def threshold_book(month: int = 7, near_p80: float = 0.15) -> ThresholdBook:
    bands = {}
    for slot in ("next", "near_quarter", "far_quarter"):
        p80 = near_p80 if slot == "near_quarter" else 0.20
        bands[slot] = ThresholdBand(
            slot=slot,
            calendar_month=month,
            p5=-0.05,
            p10=-0.04,
            p20=-0.02,
            p80=p80,
            p90=p80 + 0.02,
            p95=p80 + 0.04,
            count=60,
            source=DAILY_THRESHOLD_SOURCE,
            version=DAILY_THRESHOLD_VERSION,
        )
    return ThresholdBook(bands, DAILY_THRESHOLD_SOURCE, DAILY_THRESHOLD_VERSION, "minute history absent")


def quote(symbol: str, futures: float, open_interest: float, volume: float = 1000) -> dict:
    date_value = dt.date(2026, 7, 21)
    clock = dt.time(10, 0)
    timestamp = f"{date_value.isoformat()}T{clock.isoformat()}"
    return {
        "date": date_value,
        "symbol": symbol,
        "spot_price": 5000.0,
        "futures_price": futures,
        "spot_time": clock,
        "futures_time": clock,
        "spot_quote_timestamp": timestamp,
        "futures_quote_timestamp": timestamp,
        "quote_timestamp": timestamp,
        "volume": volume,
        "open_interest": open_interest,
        "spot_source": "test_spot",
        "futures_source": "test_futures",
    }


class DynamicSelectionTests(unittest.TestCase):
    def test_daily_replay_reports_zero_one_two_bp_without_using_current_observation(self):
        rows = []
        for year in range(2020, 2026):
            for day in range(1, 11):
                date_value = dt.date(year, 7, day)
                for slot_index, slot in enumerate(("front", "next", "near_quarter", "far_quarter")):
                    rows.append(
                        {
                            "date": date_value.isoformat(),
                            "symbol": f"IH{year % 100:02d}{slot_index + 7:02d}",
                            "slot": slot,
                            "dte": 30 + slot_index * 60,
                            "basis_pct": 0.01 + slot_index * 0.002,
                            "annualized_basis_pct": 0.08 + slot_index * 0.01,
                            "open_interest": 400 - slot_index * 50,
                            "volume": 100,
                        }
                    )
        result = replay_daily_selection(rows, minimum_history=5)
        self.assertEqual(set(result["cost_scenarios"]), {"0bp", "1bp", "2bp"})
        self.assertGreater(result["cost_scenarios"]["1bp"]["evaluated_days"], 0)
        self.assertEqual(result["confirmation_unit"], "completed_daily_observation")

    def test_accepted_schema2_minutes_replace_daily_fallback_by_role_and_month(self):
        output = TEST_ROOT / "dynamic_threshold_fixture"
        output.mkdir(parents=True, exist_ok=True)
        metadata = output / "ih_minute_thresholds.json"
        minutes = output / "ih_dynamic_contract_minutes_3y.csv"
        metadata.write_text(
            json.dumps({"schema_version": 2, "status": "accepted", "threshold_version": "fixture_v2"}),
            encoding="utf-8",
        )
        lines = ["timestamp,date,symbol,slot,annualized_basis_pct"]
        for index, slot in enumerate(("next", "near_quarter", "far_quarter")):
            lines.append(f"2026-07-20T10:0{index}:00+08:00,2026-07-20,IH260{index + 8},{slot},{0.01 + index / 100:.4f}")
        minutes.write_text("\n".join(lines) + "\n", encoding="utf-8")
        with mock.patch("ih_basis.dynamic_selection.MIN_MINUTE_OBSERVATIONS", 1):
            book = load_dynamic_thresholds(output, dt.date(2026, 7, 21))
        self.assertEqual(book.source, "minute_1m_dynamic_slot_month")
        self.assertEqual(book.version, "fixture_v2")
        self.assertNotIn("front", book.bands)
        self.assertAlmostEqual(book.band("near_quarter").p80, 0.02)
        self.assertAlmostEqual(book.band("near_quarter").p95, 0.02)

    def test_daily_fallback_envelopes_the_alert_percentiles(self):
        output = TEST_ROOT / "daily_envelope_fixture"
        output.mkdir(parents=True, exist_ok=True)
        lines = ["date,symbol,slot,annualized_basis_pct"]
        for slot_index, slot in enumerate(("next", "near_quarter", "far_quarter"), 1):
            for year in (2023, 2024, 2025, 2026):
                for day in range(1, 16):
                    lines.append(f"{year}-07-{day:02d},IH{year % 100:02d}{slot_index + 7:02d},{slot},0.0")
            older_index = 0
            for year in range(2015, 2023):
                for day in range(1, 16):
                    value = -0.5 if older_index < 60 else 0.5
                    lines.append(f"{year}-07-{day:02d},IH{year % 100:02d}{slot_index + 7:02d},{slot},{value}")
                    older_index += 1
        (output / "ih_basis_history.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
        book = load_dynamic_thresholds(output, dt.date(2026, 7, 21))
        band = book.band("next")
        self.assertLess(band.p10, 0.0)
        self.assertLess(band.p20, 0.0)
        self.assertGreater(band.p80, 0.0)
        self.assertGreater(band.p90, 0.0)

    def setUp(self):
        self.current = dt.datetime(2026, 7, 21, 10, 0, tzinfo=BEIJING_TZ)

    def test_listed_contracts_shift_after_third_friday(self):
        self.assertEqual(listed_contract_symbols(dt.date(2026, 7, 10)), ["IH2607", "IH2608", "IH2609", "IH2612"])
        self.assertEqual(listed_contract_symbols(dt.date(2026, 7, 21)), ["IH2608", "IH2609", "IH2612", "IH2703"])
        self.assertEqual(
            listed_contract_symbol_candidates(dt.date(2026, 7, 21)),
            ["IH2607", "IH2608", "IH2609", "IH2612", "IH2703"],
        )

    def test_excludes_front_takes_top_two_oi_and_defaults_nearer(self):
        rows = make_candidate_rows(
            [
                quote("IH2608", 4950, 200000),
                quote("IH2609", 4900, 190000),
                quote("IH2612", 4700, 80000),
                quote("IH2703", 4500, 5000),
            ],
            threshold_book(near_p80=0.30),
            self.current,
        )
        selected, rows, state = select_candidate(rows, default_selection_state())
        self.assertEqual(selected["symbol"], "IH2609")
        self.assertTrue(next(row for row in rows if row["symbol"] == "IH2608")["excluded_front"])
        self.assertEqual(
            {row["symbol"] for row in rows if row["candidate_pool"]},
            {"IH2609", "IH2612"},
        )
        self.assertEqual(state["selection_reason"], "default_nearer_top2")

    def test_far_requires_p80_advantage_and_five_minutes(self):
        book = threshold_book(near_p80=0.15)
        state = default_selection_state()
        selected = None
        for index in range(5):
            rows = make_candidate_rows(
                [
                    quote("IH2608", 4950, 200000),
                    quote("IH2609", 4950, 190000),
                    quote("IH2612", 4500, 80000),
                    quote("IH2703", 4400, 5000),
                ],
                book,
                self.current + dt.timedelta(minutes=index),
            )
            selected, _rows, state = select_candidate(rows, state)
        self.assertEqual(selected["symbol"], "IH2612")
        self.assertEqual(state["mode"], "far_override")

    def test_far_does_not_override_when_below_its_same_slot_p80(self):
        rows = make_candidate_rows(
            [
                quote("IH2608", 4950, 200000),
                quote("IH2609", 4900, 190000),
                quote("IH2612", 4700, 80000),
                quote("IH2703", 4500, 5000),
            ],
            threshold_book(near_p80=0.30),
            self.current,
        )
        state = default_selection_state()
        for _ in range(6):
            selected, _rows, state = select_candidate(rows, state)
        self.assertEqual(selected["symbol"], "IH2609")

    def test_far_switches_back_after_advantage_below_one_point_for_five_minutes(self):
        state = {
            **default_selection_state(),
            "mode": "far_override",
            "selected_symbol": "IH2612",
        }
        rows = make_candidate_rows(
            [
                quote("IH2608", 4950, 200000),
                quote("IH2609", 4700, 190000),
                quote("IH2612", 4800, 80000),
                quote("IH2703", 4500, 5000),
            ],
            threshold_book(near_p80=0.15),
            self.current,
        )
        for _ in range(4):
            selected, _rows, state = select_candidate(rows, state)
            self.assertEqual(selected["symbol"], "IH2612")
        selected, _rows, state = select_candidate(rows, state)
        self.assertEqual(selected["symbol"], "IH2609")
        self.assertEqual(state["mode"], "default")

    def test_duplicate_minutes_do_not_advance_far_confirmation(self):
        rows = make_candidate_rows(
            [
                quote("IH2608", 4950, 200000),
                quote("IH2609", 4950, 190000),
                quote("IH2612", 4500, 80000),
                quote("IH2703", 4400, 5000),
            ],
            threshold_book(near_p80=0.15),
            self.current,
        )
        state = default_selection_state()
        for _ in range(8):
            selected, _rows, state = select_candidate(rows, state, advance=False)
        self.assertEqual(selected["symbol"], "IH2609")
        self.assertEqual(state["entry_count"], 0)

    def test_selection_state_migration_preserves_contract_and_resets_counts(self):
        migrated = migrate_selection_state(
            {
                "schema_version": 1,
                "method": "exclude_front_top2_oi_guarded_far_v1",
                "mode": "far_override",
                "selected_symbol": "IH2612",
                "entry_count": 4,
                "exit_count": 3,
            }
        )
        self.assertEqual(migrated["mode"], "far_override")
        self.assertEqual(migrated["selected_symbol"], "IH2612")
        self.assertEqual(migrated["entry_count"], 0)
        self.assertEqual(migrated["exit_count"], 0)

    def test_current_snapshot_prefers_2609_because_2612_is_below_july_near_quarter_p80(self):
        rows = make_candidate_rows(
            [
                quote("IH2608", 7647.0, 56274, 36244),
                quote("IH2609", 7603.6, 189919, 125970),
                quote("IH2612", 7417.6, 74820, 23772),
                quote("IH2703", 7264.2, 5071, 4216),
            ],
            threshold_book(near_p80=0.12),
            self.current,
        )
        # Override the helper's spot to the observed same-time SSE 50 value.
        for row in rows:
            row["spot_price"] = 7680.6351
        selected, _rows, _state = select_candidate(rows, default_selection_state())
        self.assertEqual(selected["symbol"], "IH2609")


if __name__ == "__main__":
    unittest.main()
