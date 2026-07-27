from __future__ import annotations

import datetime as dt
import os
import shutil
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from ih_basis.minute_history import (
    BEIJING_TZ,
    THRESHOLD_VERSION,
    build_continuous_minute_rows,
    build_dynamic_minute_rows,
    contract_symbols,
    import_minute_history,
    load_minute_threshold_values,
    validate_minute_history,
)
from ih_basis.realtime import load_thresholds, make_realtime_row


TEST_ROOT = Path(tempfile.gettempdir()) / f"monitor-ih-basis-realtime-minute-tests-{os.getpid()}"


def tearDownModule() -> None:
    shutil.rmtree(TEST_ROOT, ignore_errors=True)


def spot(timestamp: dt.datetime, close: float = 5000.0) -> dict:
    return {"timestamp": timestamp, "close": close, "source": "test_spot"}


def future(timestamp: dt.datetime, symbol: str, close: float) -> dict:
    return {
        "timestamp": timestamp,
        "symbol": symbol,
        "close": close,
        "volume": 100.0,
        "open_interest": 200.0,
        "source": "test_future",
    }


class MinuteHistoryTests(unittest.TestCase):
    def test_contract_list_includes_next_month(self):
        symbols = contract_symbols(dt.date(2023, 7, 21), dt.date(2026, 7, 20))
        self.assertEqual(symbols[0], "IH2307")
        self.assertEqual(symbols[-1], "IH2608")

    def test_exact_minute_alignment_and_five_session_roll(self):
        first = dt.datetime(2026, 7, 9, 9, 31, tzinfo=BEIJING_TZ)
        second = dt.datetime(2026, 7, 10, 9, 31, tzinfo=BEIJING_TZ)
        missing = dt.datetime(2026, 7, 10, 9, 32, tzinfo=BEIJING_TZ)
        spots = [spot(first), spot(second), spot(missing)]
        futures = [
            future(first, "IH2607", 4950.0),
            future(first, "IH2608", 4900.0),
            future(second, "IH2607", 4950.0),
            future(second, "IH2608", 4900.0),
        ]
        rows, diagnostics = build_continuous_minute_rows(spots, futures, Path("missing-output"))
        self.assertEqual([row["symbol"] for row in rows], ["IH2607", "IH2608"])
        self.assertEqual(len(rows), 2)
        self.assertEqual(diagnostics["spot_by_day"][dt.date(2026, 7, 10)], 2)
        self.assertEqual(diagnostics["aligned_by_day"][dt.date(2026, 7, 10)], 1)
        self.assertAlmostEqual(rows[0]["basis_pct"], 0.01)

    def test_dynamic_history_keeps_contract_roles_and_requires_open_interest(self):
        timestamp = dt.datetime(2026, 7, 21, 9, 31, tzinfo=BEIJING_TZ)
        symbols = ("IH2608", "IH2609", "IH2612", "IH2703")
        futures = [future(timestamp, symbol, 4900.0 - index * 20) for index, symbol in enumerate(symbols)]
        futures[-1]["open_interest"] = None
        rows, diagnostics = build_dynamic_minute_rows([spot(timestamp)], futures, Path("missing-output"))
        self.assertEqual([row["slot"] for row in rows], ["front", "next", "near_quarter"])
        self.assertEqual([row["symbol"] for row in rows], list(symbols[:3]))
        self.assertEqual(diagnostics["slot_minutes_by_day"][timestamp.date()]["next"], 1)
        self.assertEqual(diagnostics["aligned_by_day"][timestamp.date()], 0)

    def test_small_fixture_validation_can_exercise_acceptance_rules(self):
        rows = [
            {"timestamp": "2026-07-20T09:31:00+08:00", "date": "2026-07-20", "annualized_basis_pct": 0.1},
            {"timestamp": "2026-07-20T09:32:00+08:00", "date": "2026-07-20", "annualized_basis_pct": 0.2},
        ]
        diagnostics = {
            "spot_by_day": {dt.date(2026, 7, 20): 2},
            "aligned_by_day": {dt.date(2026, 7, 20): 2},
        }
        result = validate_minute_history(
            rows,
            diagnostics,
            dt.date(2026, 7, 20),
            dt.date(2026, 7, 20),
            Path("missing-output"),
            min_day_coverage=1.0,
            min_bars_per_day=2,
            min_crosschecks=0,
        )
        self.assertTrue(result["accepted"])

    def test_realtime_prefers_validated_minute_thresholds(self):
        with mock.patch(
            "ih_basis.realtime.compute_minute_thresholds",
            return_value=(-0.03, 0.18, 180000, {"threshold_version": THRESHOLD_VERSION}),
        ):
            thresholds = load_thresholds(Path("missing-output"), dt.date(2026, 7, 21))
        self.assertEqual(thresholds.source, "minute_1m_all_valid")
        self.assertEqual(thresholds.count, 180000)
        quote = {
            "date": dt.date(2026, 7, 21),
            "symbol": "IH2608",
            "spot_price": 5000.0,
            "futures_price": 4900.0,
            "spot_quote_timestamp": "2026-07-21T10:00:00",
            "futures_quote_timestamp": "2026-07-21T10:00:00",
            "spot_source": "test",
            "futures_source": "test",
        }
        row = make_realtime_row(quote, dt.datetime(2026, 7, 21, 10, 0, tzinfo=BEIJING_TZ), thresholds)
        self.assertEqual(row["threshold_source"], "minute_1m_all_valid")
        self.assertEqual(row["threshold_version"], THRESHOLD_VERSION)

    def test_generic_csv_partial_import_never_activates_thresholds(self):
        root = TEST_ROOT / "generic"
        if root.exists():
            for path in root.rglob("*"):
                if path.is_file():
                    path.chmod(stat.S_IREAD | stat.S_IWRITE)
            shutil.rmtree(root)
        root.mkdir(parents=True)
        spot_path = root / "spot.csv"
        futures_dir = root / "futures"
        futures_dir.mkdir()
        spot_path.write_text(
            "timestamp,close\n2026-07-20 09:30,5000\n2026-07-20 09:31,5001\n",
            encoding="utf-8",
        )
        (futures_dir / "futures_IH2608.csv").write_text(
            "timestamp,close,volume,open_interest\n"
            "2026-07-20 09:30,4900,10,20\n2026-07-20 09:31,4901,11,21\n",
            encoding="utf-8",
        )
        output = root / "output"
        try:
            metadata = import_minute_history(
                provider="csv",
                start=dt.date(2026, 7, 20),
                end=dt.date(2026, 7, 20),
                output_dir=output,
                spot_file=spot_path,
                futures_path=futures_dir,
                bar_time="start",
                allow_partial=True,
            )
            self.assertEqual(metadata["status"], "rejected")
            self.assertTrue(metadata["validation"]["partial_import"])
            self.assertTrue((output / "ih_front_basis_minutes_3y.csv").exists())
            self.assertTrue((output / "ih_dynamic_contract_minutes_3y.csv").exists())
            self.assertEqual(metadata["validation"]["minute_rows"], 2)
        finally:
            for path in root.rglob("*"):
                if path.is_file():
                    path.chmod(stat.S_IREAD | stat.S_IWRITE)

    def test_provider_history_wins_over_local_quote_in_same_minute(self):
        output = TEST_ROOT / "merge"
        output.mkdir(parents=True, exist_ok=True)
        (output / "ih_minute_thresholds.json").write_text(
            '{"schema_version": 1, "status": "accepted"}', encoding="utf-8"
        )
        (output / "ih_front_basis_minutes_3y.csv").write_text(
            "timestamp,date,annualized_basis_pct\n"
            "2026-07-20T10:00:00+08:00,2026-07-20,0.10\n",
            encoding="utf-8",
        )
        (output / "ih_realtime_basis_minutes.csv").write_text(
            "quote_timestamp,date,annualized_basis_pct\n"
            "2026-07-20T10:00:57,2026-07-20,0.20\n",
            encoding="utf-8",
        )
        with mock.patch("ih_basis.minute_history.MIN_THRESHOLD_OBSERVATIONS", 1):
            values, _metadata = load_minute_threshold_values(output, dt.date(2026, 7, 21))
        self.assertEqual(values, [0.10])


if __name__ == "__main__":
    unittest.main()
