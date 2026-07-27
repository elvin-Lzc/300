from __future__ import annotations

import csv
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
    CANDIDATES_CSV,
    SELECTION_STATE_JSON,
    ThresholdBand,
    ThresholdBook,
    classify_basis_level,
    listed_contract_symbols,
)
from ih_basis.realtime import (
    ALERT_STATE_JSON,
    CSV_FIELDS,
    DAILY_CLOSES_CSV,
    LATEST_JSON,
    MINUTES_CSV,
    RUNTIME_STATUS_JSON,
    STOP_FILE,
    SingleInstanceLock,
    StaleQuoteError,
    append_minute_row,
    evaluate_alert_state,
    get_realtime_status,
    load_alert_state,
    load_thresholds,
    make_realtime_row,
    mark_email_sent,
    market_phase,
    run_daemon,
    run_once,
    run_resident,
    select_active_universe,
    upsert_daily_close,
    validate_quote_freshness,
    validate_universe_freshness,
)


TEST_ROOT = Path(tempfile.gettempdir()) / f"monitor-ih-basis-realtime-realtime-tests-{os.getpid()}"


def tearDownModule() -> None:
    shutil.rmtree(TEST_ROOT, ignore_errors=True)


def fixture_directory(name: str) -> Path:
    path = TEST_ROOT / name
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir(parents=True, exist_ok=True)
    for filename in (
        MINUTES_CSV,
        DAILY_CLOSES_CSV,
        LATEST_JSON,
        ALERT_STATE_JSON,
        CANDIDATES_CSV,
        SELECTION_STATE_JSON,
        RUNTIME_STATUS_JSON,
        STOP_FILE,
        "ih_realtime_monitor.pid.json",
        "ih_realtime_monitor.lock",
        "monitor.lock",
    ):
        target = path / filename
        if target.exists():
            target.unlink()
    return path


def live_quote(
    date_value: dt.date = dt.date(2026, 7, 20),
    clock: dt.time = dt.time(10, 0),
    spot: float = 5000.0,
    futures: float = 4900.0,
    symbol: str = "IH2608",
) -> dict:
    timestamp = f"{date_value.isoformat()}T{clock.isoformat()}"
    return {
        "date": date_value,
        "symbol": symbol,
        "spot_price": spot,
        "futures_price": futures,
        "spot_time": clock,
        "futures_time": clock,
        "spot_quote_timestamp": timestamp,
        "futures_quote_timestamp": timestamp,
        "spot_source": "test_spot",
        "futures_source": "test_futures",
    }


def dynamic_thresholds(month: int = 7) -> ThresholdBook:
    bands = {
        slot: ThresholdBand(
            slot=slot,
            calendar_month=month,
            p5=-0.20,
            p10=-0.10,
            p20=-0.05,
            p80=0.08,
            p90=0.10,
            p95=0.20,
            count=700,
            source="test",
            version="test_v3",
        )
        for slot in ("next", "near_quarter", "far_quarter")
    }
    return ThresholdBook(bands, "test", "test_v3")


def live_universe(current: dt.datetime, open_interests=(50000, 190000, 75000, 5000)) -> list[dict]:
    prices = (4950.0, 4930.0, 4880.0, 4820.0)
    rows = []
    for symbol, price, open_interest in zip(listed_contract_symbols(current.date()), prices, open_interests):
        row = live_quote(
            date_value=current.date(),
            clock=current.time().replace(tzinfo=None),
            futures=price,
            symbol=symbol,
        )
        row.update(volume=1000.0, open_interest=open_interest)
        rows.append(row)
    return rows


class RealtimeCoreTests(unittest.TestCase):
    def test_market_phases(self):
        def at(hour, minute):
            return dt.datetime(2026, 7, 20, hour, minute, tzinfo=BEIJING_TZ)

        self.assertEqual(market_phase(at(9, 25)), "premarket")
        self.assertEqual(market_phase(at(9, 30)), "morning")
        self.assertEqual(market_phase(at(11, 31)), "lunch")
        self.assertEqual(market_phase(at(13, 0)), "afternoon")
        self.assertEqual(market_phase(at(15, 1)), "closing")
        self.assertEqual(market_phase(at(15, 2)), "closed")

    def test_quote_freshness_requires_today_and_ninety_seconds(self):
        current = dt.datetime(2026, 7, 20, 10, 1, 29, tzinfo=BEIJING_TZ)
        validate_quote_freshness(live_quote(), current)
        with self.assertRaises(StaleQuoteError):
            validate_quote_freshness(live_quote(), current + dt.timedelta(seconds=2))
        with self.assertRaises(StaleQuoteError):
            validate_quote_freshness(live_quote(dt.date(2026, 7, 17)), current)

    def test_universe_requires_valid_open_interest_for_all_four_contracts(self):
        current = dt.datetime(2026, 7, 21, 10, 0, tzinfo=BEIJING_TZ)
        with self.assertRaises(StaleQuoteError):
            validate_universe_freshness(live_universe(current, (50000, 190000, 75000, 0)), current)

    def test_expiry_week_front_does_not_block_non_front_candidates(self):
        current = dt.datetime(2026, 7, 13, 10, 0, tzinfo=BEIJING_TZ)
        validate_universe_freshness(live_universe(current), current)

    def test_holiday_shifted_front_universe_is_accepted_after_third_friday(self):
        current = dt.datetime(2026, 7, 21, 10, 0, tzinfo=BEIJING_TZ)
        symbols = listed_contract_symbols(dt.date(2026, 7, 17))
        rows = []
        for symbol in symbols:
            row = live_quote(
                date_value=current.date(),
                clock=current.time().replace(tzinfo=None),
                symbol=symbol,
            )
            row.update(volume=1000.0, open_interest=1000.0)
            rows.append(row)
        validate_universe_freshness(rows, current)
        selected = select_active_universe(rows, current)
        self.assertEqual([row["symbol"] for row in selected], symbols)

    def test_raw_and_annualized_values_and_only_annualized_classification(self):
        current = dt.datetime(2026, 7, 20, 10, 0, 20, tzinfo=BEIJING_TZ)
        row = make_realtime_row(live_quote(), current, (-0.5, 0.30, 700))
        self.assertAlmostEqual(row["basis_pct"], 0.02)
        self.assertAlmostEqual(row["annualized_basis_pct"], 0.02 * 365 / 32)
        self.assertEqual(row["extreme"], "normal")

    def test_under_five_days_has_no_annualized_signal(self):
        date_value = dt.date(2026, 8, 17)
        current = dt.datetime(2026, 8, 17, 10, 0, 20, tzinfo=BEIJING_TZ)
        quote = live_quote(date_value=date_value, symbol="IH2608")
        row = make_realtime_row(quote, current, (-0.1, 0.1, 700))
        self.assertEqual(row["dte"], 4)
        self.assertIsNone(row["annualized_basis_pct"])
        self.assertEqual(row["extreme"], "unavailable")

    def test_p10_p20_p80_p90_classification_boundaries(self):
        self.assertEqual(classify_basis_level(0.08, -0.10, -0.05, 0.08, 0.10), "deep_discount")
        self.assertEqual(classify_basis_level(0.10, -0.10, -0.05, 0.08, 0.10), "extreme_discount")
        self.assertEqual(classify_basis_level(-0.05, -0.10, -0.05, 0.08, 0.10), "deep_premium")
        self.assertEqual(classify_basis_level(-0.10, -0.10, -0.05, 0.08, 0.10), "extreme_premium")
        self.assertEqual(classify_basis_level(0.00, -0.10, -0.05, 0.08, 0.10), "normal")

    def test_positive_discount_below_positive_p20_is_not_mislabeled_as_premium(self):
        self.assertEqual(classify_basis_level(0.04, 0.02, 0.06, 0.10, 0.12, 0.007), "normal")
        self.assertEqual(classify_basis_level(-0.01, 0.02, 0.06, 0.10, 0.12, -0.002), "extreme_premium")

    def test_deep_then_extreme_email_once_per_tier_and_normal_rearms(self):
        current = dt.datetime(2026, 7, 20, 10, 0, tzinfo=BEIJING_TZ)
        state = {"schema_version": 2, "metric": "annualized_basis_pct", "armed": True, "active_extreme": "normal"}
        state, notify = evaluate_alert_state(state, "deep_discount", "2026-07-20T10:00:00")
        self.assertTrue(notify)
        state = mark_email_sent(
            state,
            {"alert_level": "deep_discount", "extreme": "deep_discount", "quote_timestamp": "2026-07-20T10:00:00"},
            current,
        )
        state, notify = evaluate_alert_state(state, "deep_discount", "2026-07-20T10:01:00")
        self.assertFalse(notify)
        state, notify = evaluate_alert_state(state, "extreme_discount", "2026-07-20T10:02:00")
        self.assertTrue(notify)
        state = mark_email_sent(
            state,
            {"alert_level": "extreme_discount", "extreme": "extreme_discount", "quote_timestamp": "2026-07-20T10:02:00"},
            current,
        )
        state, notify = evaluate_alert_state(state, "extreme_discount", "2026-07-20T10:03:00")
        self.assertFalse(notify)
        state, notify = evaluate_alert_state(state, "deep_premium", "2026-07-20T10:04:00")
        self.assertFalse(notify)
        state, notify = evaluate_alert_state(state, "normal", "2026-07-20T10:05:00")
        self.assertFalse(notify)
        self.assertTrue(state["armed"])
        state, notify = evaluate_alert_state(state, "deep_premium", "2026-07-20T10:06:00")
        self.assertTrue(notify)

    def test_first_extreme_email_suppresses_later_deep_downgrade(self):
        current = dt.datetime(2026, 7, 20, 10, 0, tzinfo=BEIJING_TZ)
        state, notify = evaluate_alert_state(
            {"schema_version": 3, "metric": "annualized_basis_pct"},
            "extreme_premium",
            "2026-07-20T10:00:00",
        )
        self.assertTrue(notify)
        state = mark_email_sent(
            state,
            {"alert_level": "extreme_premium", "extreme": "extreme_premium", "quote_timestamp": "2026-07-20T10:00:00"},
            current,
        )
        state, notify = evaluate_alert_state(state, "deep_premium", "2026-07-20T10:01:00")
        self.assertFalse(notify)


class RealtimeOutputTests(unittest.TestCase):
    def test_old_alert_lock_migrates_without_duplicate_email(self):
        output = fixture_directory("alert_migration")
        state_path = output / ALERT_STATE_JSON
        state_path.write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "metric": "annualized_basis_pct",
                    "armed": False,
                    "active_extreme": "extreme_discount",
                    "last_email_status": "sent",
                }
            ),
            encoding="utf-8",
        )
        state = load_alert_state(state_path)
        self.assertEqual(state["schema_version"], 3)
        self.assertEqual(state["notified_levels"], ["deep_discount", "extreme_discount"])
        state, notify = evaluate_alert_state(state, "extreme_discount", "2026-07-21T10:00:00")
        self.assertFalse(notify)

    def test_csv_schema_upgrade_preserves_old_rows_and_adds_new_fields(self):
        output = fixture_directory("csv_schema")
        path = output / MINUTES_CSV
        path.write_text("quote_timestamp,symbol\n2026-07-20T10:00:00,IH2609\n", encoding="utf-8-sig")
        append_minute_row(
            {
                "quote_timestamp": "2026-07-20T10:01:00",
                "symbol": "IH2609",
                "annualized_p80": 0.08,
                "alert_level": "deep_discount",
                "notified_levels": "deep_discount",
            },
            path,
        )
        with path.open("r", newline="", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle)
            rows = list(reader)
            self.assertEqual(tuple(reader.fieldnames or ()), tuple(CSV_FIELDS))
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["symbol"], "IH2609")
        self.assertEqual(rows[1]["alert_level"], "deep_discount")

    def test_dynamic_run_writes_four_candidates_and_selects_nearer_top_two(self):
        output = fixture_directory("dynamic_once")
        current = dt.datetime(2026, 7, 21, 10, 0, tzinfo=BEIJING_TZ)
        sent = []
        result = run_once(
            output_dir=output,
            now=current,
            thresholds=dynamic_thresholds(),
            universe_fetcher=lambda _now: live_universe(current),
            email_sender=lambda *args: sent.append(args),
        )
        self.assertEqual(result["symbol"], "IH2609")
        self.assertEqual(result["slot"], "next")
        self.assertEqual(result["selection_reason"], "default_nearer_top2")
        self.assertEqual(result["alert_level"], "deep_discount")
        self.assertEqual(len(sent), 1)
        self.assertEqual(result["alert"]["notified_levels"], ["deep_discount"])
        with (output / CANDIDATES_CSV).open("r", newline="", encoding="utf-8-sig") as handle:
            candidates = list(csv.DictReader(handle))
        self.assertEqual(len(candidates), 4)
        self.assertIn("annualized_p80", candidates[0])
        self.assertIn("alert_level", candidates[0])
        self.assertEqual(
            [row["symbol"] for row in candidates if row["candidate_pool"] == "True"],
            ["IH2609", "IH2612"],
        )

    def test_run_once_writes_one_row_and_sends_once(self):
        sent = []

        def sender(subject, body, attachments):
            sent.append((subject, body, attachments))

        output = fixture_directory("send_once")
        current = dt.datetime(2026, 7, 20, 10, 0, 20, tzinfo=BEIJING_TZ)
        fetcher = lambda symbol: live_quote(futures=4900.0, symbol=symbol)
        first = run_once(
            output_dir=output,
            now=current,
            thresholds=(-0.10, 0.20, 700),
            quote_fetcher=fetcher,
            email_sender=sender,
        )
        second = run_once(
            output_dir=output,
            now=current + dt.timedelta(seconds=30),
            thresholds=(-0.10, 0.20, 700),
            quote_fetcher=fetcher,
            email_sender=sender,
        )
        self.assertEqual(first["extreme"], "extreme_discount")
        self.assertEqual(len(sent), 1)
        self.assertTrue(second["duplicate_quote"])
        with (output / MINUTES_CSV).open("r", newline="", encoding="utf-8-sig") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 1)
        state = load_alert_state(output / ALERT_STATE_JSON)
        self.assertFalse(state["armed"])
        latest = json.loads((output / LATEST_JSON).read_text(encoding="utf-8"))
        self.assertEqual(latest["alert"]["last_email_status"], "sent")

    def test_email_failure_remains_armed_and_retries_on_new_quote(self):
        attempts = []

        def failing_sender(subject, body, attachments):
            attempts.append(subject)
            raise RuntimeError("smtp unavailable")

        output = fixture_directory("retry")
        current = dt.datetime(2026, 7, 20, 10, 0, 20, tzinfo=BEIJING_TZ)
        run_once(
            output_dir=output,
            now=current,
            thresholds=(-0.10, 0.20, 700),
            quote_fetcher=lambda symbol: live_quote(futures=4900.0, symbol=symbol),
            email_sender=failing_sender,
        )
        run_once(
            output_dir=output,
            now=current + dt.timedelta(minutes=1),
            thresholds=(-0.10, 0.20, 700),
            quote_fetcher=lambda symbol: live_quote(clock=dt.time(10, 1), futures=4900.0, symbol=symbol),
            email_sender=failing_sender,
        )
        self.assertEqual(len(attempts), 2)
        self.assertTrue(load_alert_state(output / ALERT_STATE_JSON)["armed"])

    def test_successful_email_is_locked_before_csv_failure(self):
        output = fixture_directory("email_before_csv")
        current = dt.datetime(2026, 7, 20, 10, 0, 20, tzinfo=BEIJING_TZ)
        with mock.patch("ih_basis.realtime.append_minute_row", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                run_once(
                    output_dir=output,
                    now=current,
                    thresholds=(-0.10, 0.20, 700),
                    quote_fetcher=lambda symbol: live_quote(futures=4900.0, symbol=symbol),
                    email_sender=lambda subject, body, attachments: None,
                )
        self.assertFalse(load_alert_state(output / ALERT_STATE_JSON)["armed"])

    def test_single_instance_lock(self):
        path = fixture_directory("lock") / "monitor.lock"
        first = SingleInstanceLock(path)
        second = SingleInstanceLock(path)
        self.assertTrue(first.acquire())
        try:
            self.assertFalse(second.acquire())
        finally:
            first.release()
        self.assertTrue(second.acquire())
        second.release()

    def test_status_check_does_not_create_missing_output_directory(self):
        output = fixture_directory("status_readonly") / "missing"
        status = get_realtime_status(output)
        self.assertFalse(status["process_running"])
        self.assertFalse(output.exists())

    def test_daily_close_upsert_and_next_day_threshold_merge(self):
        output = fixture_directory("daily_close")
        close_date = dt.date(2026, 7, 20)
        close_now = dt.datetime(2026, 7, 20, 15, 0, 20, tzinfo=BEIJING_TZ)
        row = make_realtime_row(
            live_quote(date_value=close_date, clock=dt.time(15, 0), futures=4900.0),
            close_now,
            (-0.1, 0.2, 30),
        )
        upsert_daily_close(row, output / DAILY_CLOSES_CSV)
        row["futures_price"] = 4950.0
        upsert_daily_close(row, output / DAILY_CLOSES_CSV)
        with (output / DAILY_CLOSES_CSV).open("r", newline="", encoding="utf-8-sig") as handle:
            self.assertEqual(len(list(csv.DictReader(handle))), 1)

        base_start = dt.date(2026, 6, 20)
        base = [
            {
                "date": base_start + dt.timedelta(days=index),
                "annualized_basis_pct": index / 1000.0,
                "is_provisional": False,
            }
            for index in range(30)
        ]
        with (
            mock.patch("ih_basis.realtime.load_basis_history", return_value=[{}]),
            mock.patch("ih_basis.realtime.build_continuous_rows", return_value=base),
        ):
            _p5, _p95, count = load_thresholds(output, dt.date(2026, 7, 21))
        self.assertEqual(count, 31)

    def test_daemon_polls_during_session_and_exits_after_close(self):
        output = fixture_directory("daemon")
        moments = iter(
            (
                dt.datetime(2026, 7, 20, 15, 0, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 20, 15, 0, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 20, 15, 2, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 20, 15, 2, 0, tzinfo=BEIJING_TZ),
            )
        )
        with (
            mock.patch("ih_basis.realtime.load_dynamic_thresholds", return_value=dynamic_thresholds()),
            mock.patch("ih_basis.realtime.run_once", return_value={}) as poll,
        ):
            summary = run_daemon(output_dir=output, now_provider=lambda: next(moments), sleep=lambda seconds: None)
        self.assertEqual(summary["status"], "finished")
        self.assertEqual(summary["successful_quotes"], 1)
        poll.assert_called_once()

    def test_daemon_keeps_retrying_prior_date_quotes(self):
        output = fixture_directory("daemon_prior_date_retry")
        moments = iter(
            (
                dt.datetime(2026, 7, 21, 9, 40, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 9, 40, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 9, 41, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 15, 2, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 15, 2, 0, tzinfo=BEIJING_TZ),
            )
        )
        stale = StaleQuoteError("previous trading day", quote_date=dt.date(2026, 7, 20))
        with (
            mock.patch("ih_basis.realtime.load_dynamic_thresholds", return_value=dynamic_thresholds()),
            mock.patch("ih_basis.realtime.run_once", side_effect=stale) as poll,
        ):
            summary = run_daemon(output_dir=output, now_provider=lambda: next(moments), sleep=lambda seconds: None)
        self.assertEqual(summary["status"], "finished")
        self.assertEqual(summary["successful_quotes"], 0)
        self.assertEqual(poll.call_count, 2)

    def test_resident_survives_close_weekend_and_resumes_monday(self):
        output = fixture_directory("resident_across_days")
        moments = iter(
            (
                dt.datetime(2026, 7, 17, 15, 0, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 17, 15, 0, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 17, 15, 2, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 18, 10, 0, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 20, 9, 30, 0, tzinfo=BEIJING_TZ),
            )
        )

        def fake_poll(output_dir, now, thresholds):
            return make_realtime_row(
                live_quote(date_value=now.date(), clock=now.time().replace(tzinfo=None), symbol="IH2608"),
                now,
                (-0.1, 0.2, 700),
            )

        with (
            mock.patch("ih_basis.realtime.load_dynamic_thresholds", return_value=dynamic_thresholds()) as refresh,
            mock.patch("ih_basis.realtime.run_once", side_effect=fake_poll) as poll,
        ):
            summary = run_resident(
                output_dir=output,
                now_provider=lambda: next(moments),
                sleep=lambda seconds: None,
                max_iterations=4,
            )
        self.assertEqual(summary["status"], "iteration_limit")
        self.assertEqual(poll.call_count, 2)
        self.assertEqual(refresh.call_count, 2)
        with (output / DAILY_CLOSES_CSV).open("r", newline="", encoding="utf-8-sig") as handle:
            closes = list(csv.DictReader(handle))
        self.assertEqual([row["date"] for row in closes], ["2026-07-17"])
        self.assertEqual(load_alert_state(output / ALERT_STATE_JSON)["schema_version"], 3)
        selection_state = json.loads((output / SELECTION_STATE_JSON).read_text(encoding="utf-8"))
        self.assertEqual(selection_state["schema_version"], 2)
        self.assertFalse(get_realtime_status(output)["process_running"])

    def test_resident_keeps_retrying_prior_date_quotes(self):
        output = fixture_directory("resident_holiday")
        moments = iter(
            (
                dt.datetime(2026, 7, 21, 9, 39, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 9, 39, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 9, 40, 0, tzinfo=BEIJING_TZ),
                dt.datetime(2026, 7, 21, 9, 41, 0, tzinfo=BEIJING_TZ),
            )
        )
        stale = StaleQuoteError("previous trading day", quote_date=dt.date(2026, 7, 20))
        with (
            mock.patch("ih_basis.realtime.load_dynamic_thresholds", return_value=dynamic_thresholds()),
            mock.patch("ih_basis.realtime.run_once", side_effect=stale) as poll,
        ):
            run_resident(
                output_dir=output,
                now_provider=lambda: next(moments),
                sleep=lambda seconds: None,
                max_iterations=3,
            )
        self.assertEqual(poll.call_count, 3)
        runtime = json.loads((output / RUNTIME_STATUS_JSON).read_text(encoding="utf-8"))
        self.assertEqual(runtime["process_status"], "stopped")
        self.assertAlmostEqual(runtime["annualized_p80"], 0.08)


if __name__ == "__main__":
    unittest.main()
