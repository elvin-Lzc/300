---
name: monitor-ih-basis-realtime
description: Operate, inspect, test, diagnose, repair, or update the self-contained minute-level IH futures basis monitor, its non-front dynamic contract selection, and historical-minute threshold data. Use when the user mentions IH贴水、IH升水、深度贴水、极端贴水、深度升水、极端升水、非当月、次月、近季、远季、动态选约、持仓量、贴水率、年化贴水率、P10/P20/P80/P90、历史分钟数据、JQData、RQData、终端CSV导入、IH邮件提醒、漏报或重复提醒、分钟行情、后台进程、登录自启动、心跳、运行状态、监控日志，or asks whether the IH monitor is running correctly.
---

# IH Basis Realtime Monitor

Use the self-contained implementation bundled with this skill. Treat the project copy as the authoritative source and the global copy as the installed runtime; keep them byte-identical after every change. Use the project for market history, outputs, SMTP configuration, and rollback as well.

## Fixed paths

- Authoritative source: `C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控\skills\monitor-ih-basis-realtime`
- Installed skill: `C:\Users\liang\.codex\skills\monitor-ih-basis-realtime`
- Project data: `C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控`
- Manager: `scripts\manage_ih_monitor.ps1`
- Entry point: `scripts\ih_monitor_entry.py`
- Outputs: project `outputs\ih_basis`
- SMTP: project `ih_basis\config.env`, falling back to `monitor\config.env`

Always run commands with the project path as `cwd`. Never reveal SMTP values.

## Route the request

1. For status, health, latest basis, or email state, inspect without changing state.
2. For install, start, stop, status, or uninstall, use the bundled manager. Do not launch `pythonw.exe` manually.
3. For formulas, thresholds, sessions, outputs, or failure rules, read `references/runtime-contract.md`.
4. For historical minute acquisition/import, use `minute-history`; read `references/minute-history.md` before running it.
5. For behavior changes or repairs, edit the authoritative project `scripts/ih_basis/` copy, preserve state compatibility, run all tests, sync the complete skill to the installed path, verify file hashes, restart, and verify two heartbeats.

## Inspect health

Run:

```powershell
& 'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\manage_ih_monitor.ps1' -Action Status | Format-List
```

Treat the monitor as healthy only when:

- `ProcessRunning` is true.
- `RuntimeSource` points to this skill.
- `HeartbeatAt` advances across a full 60-second interval.
- `LastError` is empty.
- `ThresholdSource` is `minute_1m_dynamic_slot_month` after a three-year dataset is accepted, otherwise `daily_close_fallback_dynamic_contract` with an explicit reason.
- The latest contract is never the nearest-expiry contract. Confirm the candidate list contains four listed contracts and exactly two open-interest candidates after excluding the front.
- During an IH trading session, `LastQuoteAt` and the minute CSV advance.

If the heartbeat is stale, read `outputs\ih_basis\logs\resident-YYYY-MM.log` before restarting.

## Manage the process

Use exactly one action:

```powershell
& 'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\manage_ih_monitor.ps1' -Action Install
& 'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\manage_ih_monitor.ps1' -Action Start
& 'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\manage_ih_monitor.ps1' -Action Stop
& 'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\manage_ih_monitor.ps1' -Action Uninstall
```

- `Install` replaces the current-user login shortcut and starts the bundled resident monitor.
- `Start` is idempotent because the project output lock permits one monitor only.
- `Stop` requests cooperative exit and preserves alert state and history.
- `Uninstall` stops the monitor and removes only the IH login shortcut.
- Do not create Codex automations or Windows scheduled tasks for this monitor.

## Preserve alert semantics

- Fetch 000016 and the possible pre-/post-roll IH symbols together every 60 seconds, then require one complete current-date four-contract universe. This preserves a holiday-shifted expiring contract until it actually stops trading.
- Permanently exclude the nearest-expiry contract, retain the top two remaining contracts by open interest, and default to the nearer of those two.
- Deduct two one-basis-point sides before comparing net annualized carry. A farther candidate needs its same-role/same-calendar-month P80 plus at least one percentage point net annualized advantage for five new valid minutes. Switch back after five new valid minutes below that advantage.
- Prefer annualized P10/P20/P80/P90 from same-role, same-calendar-month, prior-three-year 1-minute bars. Retain P5/P95 for research reference and exclude the current date.
- Until minute history passes validation, use the same-role/same-month daily safety fallback and expose that source and reason.
- Apply a mandatory direction gate before percentile classification: only a positive raw basis can be deep/extreme discount, and only a negative raw basis can be deep/extreme premium. Within those directions, deep discount is P80–P90 and extreme discount is at or above P90; deep premium is P10–P20 and extreme premium is at or below P10.
- Send on the first valid deep observation, then send one escalation if the same event reaches extreme. If the first observation is already extreme, send only the extreme email.
- Lock each delivered tier only after SMTP succeeds; retry on the next new valid quote after failure. Rearm after a valid P20–P80 normal observation; a direct side-to-side switch remains the same event.
- Reject the active four-contract universe when any quote is missing, older than 90 seconds, or has invalid open interest. Apply the five-calendar-day minimum only after excluding the nearest-expiry contract.
- Keep existing alert-state files. Never clear state to force an email and never send a manual replacement unless explicitly requested.
- Never run the curve command or refresh the legacy three-year and three-month images.

## Acquire or import historical minutes

Keep provider credentials only in project `ih_basis\config.env`. Never print its values.

```powershell
# JQData trial/account
& 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' `
  'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\ih_monitor_entry.py' `
  minute-history --provider jqdata --start 2023-07-21 --end 2026-07-20

# RQData fallback
& 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' `
  'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\ih_monitor_entry.py' `
  minute-history --provider rqdata --start 2023-07-21 --end 2026-07-20

# Terminal CSV; input timestamps are minute-end by default
& 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' `
  'C:\Users\liang\.codex\skills\monitor-ih-basis-realtime\scripts\ih_monitor_entry.py' `
  minute-history --provider csv --start 2023-07-21 --end 2026-07-20 `
  --spot-file 'D:\market-data\000016_1m.csv' --futures-path 'D:\market-data\IH' --bar-time end
```

- Required provider keys are `JQDATA_USERNAME/JQDATA_PASSWORD` or `RQDATA_USERNAME/RQDATA_PASSWORD`.
- Use `--bar-time start` only when the vendor labels a bar by its opening minute.
- `--allow-partial` validates format but deliberately leaves production on daily fallback.
- Raw copies are read-only. Do not edit them; rerun with `--refresh` to replace them.
- Never activate rejected minute history manually. Fix coverage or close-price discrepancies and reimport.

## Validate changes

Set the project root, then run syntax and bundled IH tests against the authoritative source:

```powershell
$env:IH_BASIS_PROJECT_ROOT='C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控'
& 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m py_compile 'C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控\skills\monitor-ih-basis-realtime\scripts\ih_monitor_entry.py'
& 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe' -m unittest discover `
  -s 'C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控\skills\monitor-ih-basis-realtime\scripts\ih_basis' `
  -t 'C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控\skills\monitor-ih-basis-realtime\scripts' -p 'test_*.py' -v
```

After changing runtime code, stop and start with the bundled manager, then verify two consecutive heartbeats. Confirm the legacy chart timestamps did not change.

For leakage and cost-sensitivity audits, call `replay_daily_selection` on completed `ih_basis_history.csv` rows. Treat its five completed-day confirmations as an offline conservative proxy only; live switching always requires five valid minutes.

## Report results

Report process status, runtime source, heartbeat, phase, selected contract and reason, candidate comparison, gross/net annualized basis, same-role P10/P20/P80/P90 status, notified email tiers, last error, and login-startup installation. State clearly when the market is closed and no current minute quote is expected.

End with: `本监控只做行情提示，不构成投资建议。`
