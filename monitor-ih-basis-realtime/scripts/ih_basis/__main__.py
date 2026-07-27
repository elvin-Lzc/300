from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from .curve import run_curve
from .data import DEFAULT_CACHE_DIR, DEFAULT_OUTPUT_DIR
from .monitor import run_monitor
from .minute_history import import_minute_history
from .pipeline import run_research
from .realtime import (
    check_email_connection,
    get_realtime_status,
    request_resident_stop,
    run_daemon,
    run_once,
    run_resident,
)


def _date(value: str) -> dt.date:
    return dt.datetime.strptime(value, "%Y-%m-%d").date()


def _three_years_ago() -> dt.date:
    today = dt.date.today()
    try:
        return today.replace(year=today.year - 3)
    except ValueError:
        return today.replace(year=today.year - 3, day=28)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="IH贴水历史研究与实时监控")
    subparsers = parser.add_subparsers(dest="command", required=True)

    research = subparsers.add_parser("research", help="下载或更新历史数据并生成研究报告")
    research.add_argument("--start", type=_date, default=dt.date(2015, 4, 16))
    research.add_argument("--end", type=_date, default=dt.date.today())
    research.add_argument("--source", choices=("auto", "cffex", "sina"), default="auto")
    research.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    research.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    research.add_argument("--refresh", action="store_true")

    monitor = subparsers.add_parser("monitor", help="更新数据并执行每日提醒")
    monitor.add_argument("--source", choices=("auto", "cffex", "sina"), default="auto")
    monitor.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    monitor.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    monitor.add_argument("--dry-run", action="store_true")

    curve = subparsers.add_parser("curve", help="生成IH当月连续合约历史曲线（兼容命令）")
    curve.add_argument("--session", choices=("midday", "close"), required=True)
    curve.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    curve.add_argument("--no-live", action="store_true", help="仅使用本地历史数据生成曲线")

    minute_history = subparsers.add_parser("minute-history", help="下载或导入IH与上证50历史1分钟行情")
    minute_history.add_argument("--provider", choices=("jqdata", "rqdata", "csv"), required=True)
    minute_history.add_argument("--start", type=_date, default=_three_years_ago())
    minute_history.add_argument("--end", type=_date, default=dt.date.today() - dt.timedelta(days=1))
    minute_history.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)
    minute_history.add_argument("--spot-file", type=Path, help="CSV导入时的000016分钟文件")
    minute_history.add_argument("--futures-path", type=Path, help="CSV导入时的IH文件或目录")
    minute_history.add_argument("--bar-time", choices=("end", "start"), default="end", help="输入时间是分钟结束或开始")
    minute_history.add_argument("--refresh", action="store_true", help="重新下载或替换只读原始文件")
    minute_history.add_argument("--allow-partial", action="store_true", help="只验证格式；输出不会启用生产分钟阈值")

    realtime = subparsers.add_parser("realtime-monitor", help="IH分钟级贴水率和年化贴水率监控")
    realtime_mode = realtime.add_mutually_exclusive_group(required=True)
    realtime_mode.add_argument("--daemon", action="store_true", help="仅运行当前交易日")
    realtime_mode.add_argument("--resident", action="store_true", help="跨交易日常驻后台监控")
    realtime_mode.add_argument("--once", action="store_true", help="立即获取并计算一次")
    realtime_mode.add_argument("--status", action="store_true", help="查看常驻进程和最新行情状态")
    realtime_mode.add_argument("--stop", action="store_true", help="请求常驻进程安全退出")
    realtime_mode.add_argument("--check-email", action="store_true", help="验证SMTP登录但不发送邮件")
    realtime.add_argument("--output-dir", type=Path, default=DEFAULT_OUTPUT_DIR)

    args = parser.parse_args(argv)
    try:
        if args.command == "research":
            summary = run_research(
                start=args.start,
                end=args.end,
                source=args.source,
                output_dir=args.output_dir,
                cache_dir=args.cache_dir,
                refresh=args.refresh,
            )
            compact = {
                "coverage": summary["coverage"],
                "data_sources": summary["data_sources"],
                "spot_crosscheck": summary["spot_crosscheck"],
                "conclusion": summary["conclusion"],
            }
        elif args.command == "monitor":
            compact = run_monitor(
                source=args.source,
                output_dir=args.output_dir,
                cache_dir=args.cache_dir,
                dry_run=args.dry_run,
            )
        elif args.command == "curve":
            compact = run_curve(session=args.session, output_dir=args.output_dir, no_live=args.no_live)
        elif args.command == "minute-history":
            compact = import_minute_history(
                provider=args.provider,
                start=args.start,
                end=args.end,
                output_dir=args.output_dir,
                spot_file=args.spot_file,
                futures_path=args.futures_path,
                bar_time=args.bar_time,
                refresh=args.refresh,
                allow_partial=args.allow_partial,
            )
        elif args.check_email:
            compact = check_email_connection()
        elif args.once:
            compact = run_once(output_dir=args.output_dir)
        elif args.status:
            compact = get_realtime_status(output_dir=args.output_dir)
        elif args.stop:
            compact = request_resident_stop(output_dir=args.output_dir)
        elif args.resident:
            compact = run_resident(output_dir=args.output_dir)
        else:
            compact = run_daemon(output_dir=args.output_dir)
        print(json.dumps(compact, ensure_ascii=False, indent=2, default=lambda value: value.isoformat()))
        return 0
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
