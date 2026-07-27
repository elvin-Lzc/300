from __future__ import annotations

import csv
import datetime as dt
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from ih_basis.curve import (
    ALERT_METRIC,
    ALERT_SCHEMA_VERSION,
    CURVE_3M_PNG,
    CURVE_CSV,
    CURVE_PNG,
    LATEST_JSON,
    annualized_basis_rate,
    basis_rate,
    build_continuous_rows,
    classify_extreme,
    compute_prior_thresholds,
    make_live_curve_row,
    parse_live_payload,
    run_curve,
    select_live_symbol,
    trim_three_years,
    trim_months,
    update_alert_state,
    upsert_live_row,
)


TEST_ROOT = Path(tempfile.gettempdir()) / f"monitor-ih-basis-realtime-curve-tests-{os.getpid()}"


def tearDownModule() -> None:
    shutil.rmtree(TEST_ROOT, ignore_errors=True)


def business_dates(start: dt.date, end: dt.date) -> list[dt.date]:
    output = []
    cursor = start
    while cursor <= end:
        if cursor.weekday() < 5:
            output.append(cursor)
        cursor += dt.timedelta(days=1)
    return output


def basis_history_rows(start: dt.date, end: dt.date) -> list[dict]:
    rows = []
    for date_value in business_dates(start, end):
        for symbol, expiry, futures_price in (
            ("IH2505", dt.date(2025, 5, 16), 4900.0),
            ("IH2506", dt.date(2025, 6, 20), 4800.0),
        ):
            if expiry < date_value:
                continue
            rows.append(
                {
                    "date": date_value,
                    "symbol": symbol,
                    "expiry": expiry,
                    "close": futures_price,
                    "spot_close": 5000.0,
                    "source": "test_futures",
                    "spot_source": "test_spot",
                }
            )
    return rows


class CurveCoreTests(unittest.TestCase):
    def test_basis_sign(self):
        self.assertAlmostEqual(basis_rate(5000, 4900), 0.02)
        self.assertAlmostEqual(basis_rate(5000, 5100), -0.02)
        with self.assertRaises(ValueError):
            basis_rate(0, 4900)

    def test_annualized_rate_and_minimum_dte(self):
        self.assertAlmostEqual(annualized_basis_rate(0.01, 35), 0.01 * 365 / 35)
        self.assertAlmostEqual(annualized_basis_rate(-0.01, 35), -0.01 * 365 / 35)
        self.assertIsNone(annualized_basis_rate(0.01, 4))

    def test_rolls_on_fifth_trading_day_before_expiry(self):
        rows = build_continuous_rows(basis_history_rows(dt.date(2025, 5, 5), dt.date(2025, 5, 16)))
        selected = {row["date"]: row["symbol"] for row in rows}
        self.assertEqual(selected[dt.date(2025, 5, 8)], "IH2505")
        self.assertEqual(selected[dt.date(2025, 5, 9)], "IH2506")
        self.assertTrue(next(row for row in rows if row["date"] == dt.date(2025, 5, 9))["roll"])

    def test_live_symbol_uses_same_roll_rule(self):
        self.assertEqual(select_live_symbol(dt.date(2025, 5, 8)), "IH2505")
        self.assertEqual(select_live_symbol(dt.date(2025, 5, 9)), "IH2506")
        self.assertEqual(select_live_symbol(dt.date(2025, 5, 19)), "IH2506")

    def test_parse_live_pair(self):
        payload = (
            'var hq_str_nf_IH2608="7888.200,7890.600,7425.400,7444.200,57289,436778318.600,'
            '61937.000,7444.200,0.000,8701.600,7119.600,0.000,0.000,7912.000,7910.600,'
            '49676.000,7444.000,1,0.000,0,0.000,0,0.000,0,0.000,0,7444.200,2,0.000,0,'
            '0.000,0,0.000,0,0.000,0,2026-07-17,15:00:00,100,0,,,,,,,,,7624.122,上证50指数期货2608";\n'
            'var hq_str_sh000016="上证50,7900.0970,7955.6635,7513.7627,7908.7387,7474.1508,'
            '0,0,236745743,511959798327,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,0,'
            '2026-07-17,16:19:40,00,";'
        )
        quote = parse_live_payload(payload, "IH2608")
        self.assertEqual(quote["date"], dt.date(2026, 7, 17))
        self.assertEqual(quote["futures_price"], 7444.2)
        self.assertEqual(quote["spot_price"], 7513.7627)

    def test_midday_is_overwritten_by_close(self):
        quote = {
            "date": dt.date(2026, 7, 20),
            "symbol": "IH2608",
            "spot_price": 5000.0,
            "futures_price": 4900.0,
            "spot_quote_timestamp": "2026-07-20T11:30:00",
            "futures_quote_timestamp": "2026-07-20T11:30:00",
            "spot_source": "spot",
            "futures_source": "futures",
        }
        midday = make_live_curve_row(quote, "midday", "IH2608")
        quote["futures_price"] = 4950.0
        quote["spot_quote_timestamp"] = "2026-07-20T15:00:00"
        quote["futures_quote_timestamp"] = "2026-07-20T15:00:00"
        close = make_live_curve_row(quote, "close", "IH2608")
        rows = upsert_live_row([midday], close)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["session"], "close")
        self.assertFalse(rows[0]["is_provisional"])
        self.assertAlmostEqual(rows[0]["basis_pct"], 0.01)
        self.assertEqual(rows[0]["expiry"], dt.date(2026, 8, 21))
        self.assertEqual(rows[0]["dte"], 32)
        self.assertAlmostEqual(rows[0]["annualized_basis_pct"], 0.01 * 365 / 32)

    def test_thresholds_exclude_observation_date_and_provisional(self):
        start = dt.date(2024, 1, 1)
        rows = []
        for index in range(30):
            rows.append(
                {
                    "date": start + dt.timedelta(days=index),
                    "annualized_basis_pct": index / 1000,
                    "is_provisional": False,
                }
            )
        observation_date = start + dt.timedelta(days=30)
        rows.append({"date": observation_date, "annualized_basis_pct": 9.0, "is_provisional": True})
        p5, p95, count = compute_prior_thresholds(rows, observation_date)
        self.assertEqual(count, 30)
        self.assertLess(p95, 0.1)
        self.assertGreater(p5, -0.1)

    def test_three_year_window(self):
        rows = [
            {"date": dt.date(2022, 7, 1)},
            {"date": dt.date(2023, 7, 17)},
            {"date": dt.date(2026, 7, 17)},
        ]
        trimmed = trim_three_years(rows)
        self.assertEqual([row["date"] for row in trimmed], [dt.date(2023, 7, 17), dt.date(2026, 7, 17)])

    def test_three_month_window(self):
        rows = [
            {"date": dt.date(2026, 4, 16)},
            {"date": dt.date(2026, 4, 17)},
            {"date": dt.date(2026, 7, 17)},
        ]
        trimmed = trim_months(rows, 3)
        self.assertEqual([row["date"] for row in trimmed], [dt.date(2026, 4, 17), dt.date(2026, 7, 17)])

    def test_two_sided_extreme_and_event_deduplication(self):
        self.assertEqual(classify_extreme(0.03, -0.01, 0.02), "extreme_discount")
        self.assertEqual(classify_extreme(-0.02, -0.01, 0.02), "extreme_premium")
        self.assertEqual(classify_extreme(0.0, -0.01, 0.02), "normal")
        state = {"active_extreme": "normal"}
        midday = {"date": dt.date(2026, 7, 20), "session": "midday", "annualized_basis_pct": 0.03}
        state, notify = update_alert_state(state, midday, "extreme_discount")
        self.assertTrue(notify)
        self.assertEqual(state["schema_version"], ALERT_SCHEMA_VERSION)
        self.assertEqual(state["metric"], ALERT_METRIC)
        close = {"date": dt.date(2026, 7, 20), "session": "close", "annualized_basis_pct": 0.04}
        state, notify = update_alert_state(state, close, "extreme_discount")
        self.assertFalse(notify)
        next_day = {"date": dt.date(2026, 7, 21), "session": "midday", "annualized_basis_pct": -0.02}
        state, notify = update_alert_state(state, next_day, "extreme_premium")
        self.assertTrue(notify)
        normal = {"date": dt.date(2026, 7, 21), "session": "close", "annualized_basis_pct": 0.0}
        state, notify = update_alert_state(state, normal, "normal")
        self.assertFalse(notify)
        self.assertEqual(state["active_extreme"], "normal")


class CurveOutputTests(unittest.TestCase):
    def test_no_live_run_writes_csv_json_and_chart(self):
        output_dir = TEST_ROOT / "curve_fixture"
        output_dir.mkdir(parents=True, exist_ok=True)
        rows = basis_history_rows(dt.date(2025, 3, 1), dt.date(2025, 5, 16))
        history_path = output_dir / "ih_basis_history.csv"
        fields = ("date", "symbol", "expiry", "close", "spot_close", "source", "spot_source")
        with history_path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.DictWriter(handle, fieldnames=fields)
            writer.writeheader()
            for row in rows:
                item = dict(row)
                item["date"] = item["date"].isoformat()
                item["expiry"] = item["expiry"].isoformat()
                writer.writerow(item)
        summary = run_curve(
            "close",
            output_dir=output_dir,
            no_live=True,
            now=dt.datetime(2025, 5, 17, 10, 0, tzinfo=dt.timezone(dt.timedelta(hours=8))),
        )
        self.assertTrue((output_dir / CURVE_CSV).exists())
        self.assertTrue((output_dir / CURVE_PNG).exists())
        self.assertTrue((output_dir / CURVE_3M_PNG).exists())
        self.assertTrue((output_dir / LATEST_JSON).exists())
        latest = json.loads((output_dir / LATEST_JSON).read_text(encoding="utf-8"))
        self.assertEqual(latest["latest_date"], summary["latest_date"])
        self.assertIn(latest["extreme"], ("normal", "extreme_discount", "extreme_premium"))
        self.assertIn("annualized_basis_percent", latest)
        self.assertEqual(latest["outputs"]["chart_3m"], CURVE_3M_PNG)


if __name__ == "__main__":
    unittest.main()
