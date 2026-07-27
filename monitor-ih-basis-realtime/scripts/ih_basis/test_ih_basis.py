from __future__ import annotations

import csv
import datetime as dt
import io
import unittest

from ih_basis.core import (
    basis_capture_study,
    compute_basis_rows,
    contract_expiry,
    direction_event_study,
    percentile,
    percentile_rank,
    third_friday,
)
from ih_basis.data import _parse_cffex_csv, validate_spot_crosscheck


class CoreTests(unittest.TestCase):
    def test_percentile_and_rank(self):
        self.assertEqual(percentile([1, 2, 3], 0.5), 2)
        self.assertAlmostEqual(percentile([1, 2, 3, 4], 0.25), 1.75)
        self.assertAlmostEqual(percentile_rank([1, 2, 3, 4], 3), 62.5)
        self.assertIsNone(percentile_rank([], 1))

    def test_contract_expiry_uses_third_friday_or_observed(self):
        self.assertEqual(third_friday(2025, 6), dt.date(2025, 6, 20))
        estimated, source = contract_expiry("IH2506")
        self.assertEqual(estimated, dt.date(2025, 6, 20))
        self.assertEqual(source, "rule_estimated")
        observed, source = contract_expiry(
            "IH2506",
            {"IH2506": dt.date(2025, 6, 20)},
            [dt.date(2025, 6, 20), dt.date(2025, 6, 23)],
        )
        self.assertEqual(observed, dt.date(2025, 6, 20))
        self.assertEqual(source, "observed")

    def test_compute_basis_direction_and_near_expiry(self):
        start = dt.date(2024, 1, 2)
        spot = []
        futures = []
        for index in range(360):
            date_value = start + dt.timedelta(days=index)
            if date_value.weekday() >= 5:
                continue
            spot.append({"date": date_value, "close": 5000.0, "source": "test_spot"})
            futures.append(
                {
                    "date": date_value,
                    "symbol": "IH2412",
                    "open": 4900.0,
                    "high": 4910.0,
                    "low": 4890.0,
                    "close": 4900.0,
                    "volume": 1000,
                    "open_interest": 5000,
                    "settle": None,
                    "source": "test_futures",
                }
            )
        rows = compute_basis_rows(futures, spot, minimum_history=20, rolling_sessions=60)
        normal = next(row for row in rows if row["dte"] >= 5)
        self.assertAlmostEqual(normal["basis_points"], 100.0)
        self.assertAlmostEqual(normal["basis_pct"], 0.02)
        near = [row for row in rows if row["dte"] < 5]
        self.assertTrue(near)
        self.assertTrue(all(row["annualized_basis_pct"] is None for row in near))
        self.assertTrue(all(row["basis_points"] > 0 for row in rows))

    def test_signal_requires_top_two_liquidity(self):
        start = dt.date(2025, 1, 1)
        spot = []
        futures = []
        symbols = ["IH2503", "IH2504", "IH2506"]
        for day in range(90):
            date_value = start + dt.timedelta(days=day)
            if date_value.weekday() >= 5:
                continue
            spot.append({"date": date_value, "close": 5000.0, "source": "spot"})
            for rank, symbol in enumerate(symbols):
                discount = 20 + day + rank * 10
                futures.append(
                    {
                        "date": date_value,
                        "symbol": symbol,
                        "close": 5000 - discount,
                        "open": 5000 - discount,
                        "high": 5000 - discount,
                        "low": 5000 - discount,
                        "volume": 1000 - rank,
                        "open_interest": 3000 - rank * 1000,
                        "source": "futures",
                    }
                )
        rows = compute_basis_rows(futures, spot, minimum_history=10, rolling_sessions=20)
        self.assertFalse(any(row["signal"] for row in rows if row["liquidity_rank"] > 2))

    def test_direction_event_enters_next_day(self):
        start = dt.date(2025, 1, 1)
        spot = [{"date": start + dt.timedelta(days=i), "close": 100 + i, "source": "spot"} for i in range(12)]
        basis = []
        for i in range(10):
            basis.append(
                {
                    "date": start + dt.timedelta(days=i),
                    "symbol": "IH2501",
                    "slot": "front",
                    "expiry": start + dt.timedelta(days=30),
                    "dte": 30 - i,
                    "close": 95 + i,
                    "annualized_basis_pct": 0.2,
                    "rolling_3y_percentile": 95.0,
                    "liquidity_rank": 1,
                    "signal": i in (2, 3),
                }
            )
        events, _ = direction_event_study(basis, spot, horizons=(5,))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["signal_date"], start + dt.timedelta(days=2))
        self.assertEqual(events[0]["entry_date"], start + dt.timedelta(days=3))
        self.assertAlmostEqual(events[0]["return_5d"], 108 / 103 - 1)

    def test_basis_capture_excess(self):
        start = dt.date(2025, 1, 1)
        spot = [{"date": start + dt.timedelta(days=i), "close": 100 + i, "source": "spot"} for i in range(10)]
        basis = []
        for i in range(12):
            basis.append(
                {
                    "date": start + dt.timedelta(days=i),
                    "symbol": "IH2501",
                    "slot": "front",
                    "expiry": start + dt.timedelta(days=15),
                    "dte": 15 - i,
                    "close": 90 + i * 2,
                    "annualized_basis_pct": 0.2,
                    "rolling_3y_percentile": 95.0,
                    "liquidity_rank": 1,
                    "signal": i == 1,
                }
            )
        events, summary = basis_capture_study(basis, spot)
        self.assertEqual(len(events), 1)
        self.assertGreater(events[0]["basis_excess_return_gross"], 0)
        self.assertLess(events[0]["basis_excess_return_cost_2bps"], events[0]["basis_excess_return_gross"])
        self.assertEqual(summary[0]["count"], 1)


class DataTests(unittest.TestCase):
    def test_parse_cffex_csv(self):
        rows = [
            ["合约代码", "今开盘", "最高价", "最低价", "成交量", "成交金额", "持仓量", "持仓变化", "今收盘", "今结算", "前结算", "涨跌1", "涨跌2", "Delta"],
            ["IH2506", "5600", "5700", "5550", "100", "2000", "300", "10", "5650", "5640", "5630", "20", "10", ""],
        ]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        writer.writerows(rows)
        parsed = _parse_cffex_csv(buffer.getvalue().encode("gb18030"), dt.date(2025, 6, 3))
        self.assertEqual(len(parsed), 1)
        self.assertEqual(parsed[0]["symbol"], "IH2506")
        self.assertEqual(parsed[0]["open_interest"], 300)
        self.assertEqual(parsed[0]["settle"], 5640)

    def test_spot_crosscheck(self):
        date_value = dt.date(2025, 1, 2)
        primary = [{"date": date_value, "close": 5000.00}]
        secondary = [{"date": date_value, "close": 5000.05}]
        self.assertTrue(validate_spot_crosscheck(primary, secondary)["passed"])
        secondary[0]["close"] = 5000.2
        self.assertFalse(validate_spot_crosscheck(primary, secondary)["passed"])


if __name__ == "__main__":
    unittest.main()
