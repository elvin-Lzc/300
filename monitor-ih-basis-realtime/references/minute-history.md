# Historical minute data workflow

## Provider order

1. Trial JQData first with `000016.XSHG` and specific `IHYYMM.CCFX` contracts.
2. If coverage, quota, or personal-plan pricing is unsuitable, trial RQData with `000016.XSHG` and specific `IHYYMM` contracts.
3. Use licensed terminal CSV exports as the fallback. Do not use a vendor-defined continuous contract and do not substitute an ETF for the index.

The code does not buy a subscription or install provider SDKs automatically. Install the selected SDK only after the user has obtained an account. Store credentials in project `ih_basis\config.env`; never commit or copy that file into the skill.

## Generic CSV contract

- Spot CSV requires timestamp and close columns.
- Futures CSV requires timestamp, close, and symbol; symbol may instead appear in a filename such as `futures_IH2608.csv`.
- Accepted timestamp aliases: `timestamp`, `datetime`, `date_time`, `time`, `日期时间`, `时间`.
- Accepted close aliases: `close`, `spot_close`, `futures_close`, `收盘`, `收盘价`, `最新价`.
- Volume is optional, but positive open interest is required for dynamic-contract threshold acceptance. UTF-8 with BOM and GB18030 are accepted.
- Input bars must be Beijing time. `--bar-time end` keeps timestamps; `--bar-time start` adds one minute.

## Acceptance and activation

- Exact same-minute inner join; never forward-fill either leg.
- Minute-end sessions are 09:31–11:30 and 13:01–15:00.
- Preserve every specific contract and assign `front`, `next`, `near_quarter`, or `far_quarter` from that date's listed expiry order; do not build vendor main-continuous thresholds.
- Require at least 99% complete trading-day coverage, at least 230 aligned bars for each non-front role per complete day, no duplicate contract-minute keys, positive open interest, and at least 10,000 valid contract-minute observations.
- Compare final minute with daily references: SSE 50 error at most 0.1 point and IH error at most 0.2 point, with at least five checks for each leg.
- Write standardised CSV first and metadata last. Runtime switches only when metadata status is `accepted`.
- Provider history wins on overlap; locally collected candidate minutes extend the threshold window. The current date is always excluded. Thresholds are grouped by role and observation calendar month.

## Outputs

- `minute_history_raw\<provider>`: read-only source copies.
- `ih_front_basis_minutes_3y.csv`: standardised continuous 1-minute basis.
- `ih_dynamic_contract_minutes_3y.csv`: standardised specific-contract 1-minute basis with role and open interest.
- `ih_minute_thresholds.json`: provider, formula, validation, schema-2 dynamic threshold version and activation status.
