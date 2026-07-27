# IH realtime monitor contract

## Calculation and contract selection

- Raw basis rate: `(SSE 50 - IH futures) / SSE 50`; positive is discount and negative is premium.
- Annualized basis rate: `raw basis × 365 / remaining calendar days`.
- Net annualized basis: `(raw basis - 2 × 0.0001) × 365 / remaining calendar days`; this deducts one basis point for entry and one for exit.
- Fetch the possible pre-/post-roll IH symbols and identify the actual current-date four-contract universe from positive-price, positive-open-interest quotes. This retains an expiring contract when a holiday postpones its last trading day.
- Require all four active quotes to be no older than 90 seconds. Apply the five-calendar-day minimum only to non-front candidates after excluding the nearest-expiry contract.
- Sort by expiry and always exclude `front`, the nearest-expiry contract. Rank the remaining contracts by open interest, keep the top two, and default to the nearer-expiry candidate.
- The farther top-two candidate replaces the default only after five distinct valid minutes where its gross annualized basis is at or above its same-role/same-calendar-month P80 and its net annualized basis exceeds the default by at least one percentage point.
- While a farther override is active, return to the default after five distinct valid minutes with net advantage below one percentage point. Dropping below P80 is not required for the return.
- Missing or stale universe data freezes the recommendation and confirmation counters; it never causes a contract switch or alert.

## Sessions and freshness

- Poll every 60 seconds during 09:30–11:30 and 13:00–15:00 Beijing time.
- Keep the resident process alive overnight, at lunch, on weekends, and on holidays.
- Require all four IH quotes and SSE 50 to be from the current date and no more than 90 seconds old.
- After a prior-date quote persists through 09:40, expose `suspected_non_trading_day` but continue polling. A delayed data source must not suppress the rest of a valid trading day.

## Threshold and alert state

- Compute P5/P10/P20/P80/P90/P95 separately for `next`, `near_quarter`, and `far_quarter`, limited to the current observation calendar month and prior three natural years, excluding the current date.
- Activate dynamic minute thresholds only when schema-2 `ih_minute_thresholds.json` is accepted; otherwise use same-role/same-month completed daily data and expose `daily_close_fallback_dynamic_contract` plus its reason. The daily fallback conservatively envelopes the actual alert bands: low-side P10/P20 cannot be less extreme than full history, and high-side P80/P90 cannot be less extreme than full history.
- Merge accepted provider history with locally collected completed prior dates; provider history wins on overlapping timestamps.
- Direction is a mandatory first gate: only `raw basis > 0` can produce a discount alert, and only `raw basis < 0` can produce a premium alert. A positive low discount must remain `normal`, even when it is below P20.
- With a positive raw basis, `P80 <= annualized < P90` means `deep_discount`; `annualized >= P90` means `extreme_discount`.
- With a negative raw basis, `P10 < annualized <= P20` means `deep_premium`; `annualized <= P10` means `extreme_premium`. P5/P95 remain research-only references.
- Send on the first valid deep observation and once more if that continuous event escalates to extreme. If first observed at extreme, send only the extreme tier. A direct side-to-side switch remains the same episode until a valid P20–P80 normal quote rearms it.
- Mark each tier sent only after SMTP success. Preserve the pending tier after failure so the next new valid quote retries.

## Project data files

All runtime data stays under project `outputs\ih_basis`:

- `ih_realtime_basis_minutes.csv`: unique valid quote pairs and calculated metrics.
- `ih_realtime_contract_candidates.csv`: all four contracts, role, open-interest rank, gross/net annualized basis, role thresholds, confirmation counters, selection and reason.
- `ih_realtime_daily_closes.csv`: one final 15:00 observation per date.
- `ih_realtime_latest.json`: latest selected quote, complete candidates, selection state, all threshold bands, alert level, and notified email tiers.
- `ih_realtime_runtime_status.json`: PID, runtime source, phase, heartbeat, quote time, and error.
- `ih_realtime_alert_state.json`: persistent episode and successful-email lock.
- `ih_realtime_selection_state.json`: persistent far-entry/return confirmation counters and selected contract.
- `ih_front_basis_minutes_3y.csv`: accepted standardised historical minute series.
- `ih_dynamic_contract_minutes_3y.csv`: accepted per-contract minute history with market-role labels; this is the production dynamic-threshold source.
- `ih_minute_thresholds.json`: threshold version, source, coverage checks and activation status.
- `ih_realtime_monitor.lock`: single-instance operating-system lock.
- `logs\resident-YYYY-MM.log`: starts, stops, threshold refresh, holiday detection, and errors.

Do not modify `ih_front_basis_3y.png` or `ih_front_basis_3m.png` during realtime operations.

## Failure interpretation

- `waiting/closed`, `waiting/weekend`, and `waiting/lunch` are healthy waiting states when heartbeats advance. `suspected_non_trading_day` is provisional and must keep retrying current-day quotes.
- `stale_quote` blocks recording and alerts; check quote timestamps before restarting.
- `threshold_error` blocks monitoring because the signal baseline is unavailable.
- `retrying_after_error` should recover on the next minute; inspect logs if repeated.
- An SMTP failure must leave the event armed and must not be replaced with a manual email unless the user explicitly requests it.
