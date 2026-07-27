from __future__ import annotations

import datetime as dt
import json
import math
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

from .core import (
    basis_capture_study,
    build_daily_signal_rows,
    direction_event_study,
    latest_contracts,
    percentile,
    summarize_seasonal_thresholds,
    summarize_thresholds,
)
from .data import save_csv


BASIS_FIELDS = (
    "date",
    "symbol",
    "slot",
    "slot_zh",
    "expiry",
    "expiry_source",
    "dte",
    "open",
    "high",
    "low",
    "close",
    "settle",
    "volume",
    "open_interest",
    "liquidity_rank",
    "spot_close",
    "basis_points",
    "basis_pct",
    "annualized_basis_pct",
    "expanding_percentile",
    "rolling_3y_percentile",
    "seasonal_percentile",
    "grade",
    "signal",
    "source",
    "spot_source",
)


def _json_safe(value):
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, (dt.date, dt.datetime)):
        return value.isoformat()
    if isinstance(value, float) and not math.isfinite(value):
        return None
    return value


def _pct(value: Optional[float], digits: int = 2) -> str:
    return "—" if value is None else f"{value * 100:.{digits}f}%"


def _num(value: Optional[float], digits: int = 2) -> str:
    return "—" if value is None else f"{value:.{digits}f}"


def _font(size: int, bold: bool = False):
    from PIL import ImageFont

    candidates = [
        Path("C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/simhei.ttf"),
    ]
    for path in candidates:
        if path.exists():
            return ImageFont.truetype(str(path), size=size)
    return ImageFont.load_default()


def _base_image(title: str, width: int = 1400, height: int = 760):
    from PIL import Image, ImageDraw

    image = Image.new("RGB", (width, height), (249, 250, 252))
    draw = ImageDraw.Draw(image)
    draw.text((55, 28), title, fill=(25, 39, 58), font=_font(30, bold=True))
    return image, draw


def draw_basis_history(rows: Sequence[dict], path: Path) -> None:
    daily = [row for row in build_daily_signal_rows(rows) if row.get("annualized_basis_pct") is not None]
    if len(daily) < 2:
        return
    image, draw = _base_image("IH 流动性前两名中最便宜合约：年化贴水率历史")
    left, top, right, bottom = 85, 105, 1345, 660
    values = [row["annualized_basis_pct"] * 100 for row in daily]
    low = min(min(values), 0)
    high = max(max(values), 0)
    padding = max((high - low) * 0.08, 1.0)
    low -= padding
    high += padding

    def x(index: int) -> float:
        return left + (right - left) * index / max(1, len(values) - 1)

    def y(value: float) -> float:
        return top + (high - value) * (bottom - top) / max(1e-9, high - low)

    for fraction in (0, 0.25, 0.5, 0.75, 1):
        value = high - (high - low) * fraction
        yy = y(value)
        draw.line((left, yy, right, yy), fill=(220, 225, 232), width=1)
        draw.text((8, yy - 10), f"{value:.1f}%", fill=(75, 84, 99), font=_font(18))
    if low <= 0 <= high:
        draw.line((left, y(0), right, y(0)), fill=(130, 137, 148), width=2)
    points = [(x(index), y(value)) for index, value in enumerate(values)]
    draw.line(points, fill=(32, 98, 175), width=3)
    p90 = percentile(values, 0.90)
    p95 = percentile(values, 0.95)
    for value, color, label in ((p90, (218, 145, 45), "P90"), (p95, (196, 66, 62), "P95")):
        yy = y(value)
        draw.line((left, yy, right, yy), fill=color, width=2)
        draw.text((right - 75, yy - 25), f"{label} {value:.1f}%", fill=color, font=_font(17, bold=True))
    start_date, end_date = daily[0]["date"], daily[-1]["date"]
    draw.text((left, 690), start_date.isoformat(), fill=(75, 84, 99), font=_font(18))
    end_text = end_date.isoformat()
    draw.text((right - 115, 690), end_text, fill=(75, 84, 99), font=_font(18))
    draw.text((85, 725), "说明：年化指标仅用于距交割不少于5天的合约；正值代表贴水。", fill=(92, 101, 115), font=_font(18))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def draw_threshold_chart(thresholds: Sequence[dict], path: Path) -> None:
    if not thresholds:
        return
    image, draw = _base_image("IH 各期限年化贴水阈值")
    left, top, right, bottom = 105, 115, 1330, 650
    series = (("annualized_p75", "P75 较大", (65, 142, 98)), ("annualized_p90", "P90 大", (224, 151, 48)), ("annualized_p95", "P95 极端", (198, 68, 64)))
    values = [row[key] * 100 for row in thresholds for key, _, _ in series]
    low = min(0, min(values))
    high = max(values) * 1.12 if max(values) > 0 else 1

    def y(value: float) -> float:
        return top + (high - value) * (bottom - top) / max(1e-9, high - low)

    draw.line((left, y(0), right, y(0)), fill=(100, 110, 125), width=2)
    group_width = (right - left) / len(thresholds)
    bar_width = group_width / 5
    for group_index, row in enumerate(thresholds):
        center = left + group_width * (group_index + 0.5)
        for series_index, (key, _, color) in enumerate(series):
            value = row[key] * 100
            x0 = center + (series_index - 1) * bar_width - bar_width * 0.42
            x1 = x0 + bar_width * 0.84
            draw.rectangle((x0, min(y(value), y(0)), x1, max(y(value), y(0))), fill=color)
            draw.text((x0 - 5, y(value) - 26), f"{value:.1f}%", fill=color, font=_font(16, bold=True))
        label = row["slot_zh"]
        draw.text((center - 30, bottom + 18), label, fill=(40, 52, 70), font=_font(20, bold=True))
    legend_x = 770
    for _, label, color in series:
        draw.rectangle((legend_x, 70, legend_x + 24, 88), fill=color)
        draw.text((legend_x + 32, 65), label, fill=(55, 65, 80), font=_font(17))
        legend_x += 175
    draw.text((105, 715), "阈值来自当前可用历史样本；实盘提醒另外要求滚动3年P90、扩展历史P75、持仓量前两名。", fill=(92, 101, 115), font=_font(18))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def draw_forward_returns(summary: Sequence[dict], path: Path) -> None:
    if not summary:
        return
    image, draw = _base_image("大贴水事件后的上证50平均收益：信号 vs 全样本")
    left, top, right, bottom = 105, 115, 1330, 650
    values = []
    for row in summary:
        values.extend([row.get("signal_mean") or 0, row.get("baseline_mean") or 0])
    low = min(min(values), 0) * 1.25
    high = max(max(values), 0) * 1.25
    if abs(high - low) < 0.01:
        high, low = 0.01, -0.01

    def y(value: float) -> float:
        return top + (high - value) * (bottom - top) / (high - low)

    draw.line((left, y(0), right, y(0)), fill=(100, 110, 125), width=2)
    group_width = (right - left) / len(summary)
    for index, row in enumerate(summary):
        center = left + group_width * (index + 0.5)
        for offset, key, color in ((-0.48, "signal_mean", (32, 98, 175)), (0.08, "baseline_mean", (155, 164, 178))):
            value = row.get(key) or 0
            x0 = center + group_width * offset * 0.55
            x1 = x0 + group_width * 0.22
            draw.rectangle((x0, min(y(value), y(0)), x1, max(y(value), y(0))), fill=color)
            draw.text((x0 - 5, y(value) - 25 if value >= 0 else y(value) + 5), _pct(value), fill=color, font=_font(16, bold=True))
        draw.text((center - 35, bottom + 18), f"{row['horizon']}日", fill=(40, 52, 70), font=_font(20, bold=True))
    draw.rectangle((920, 68, 944, 86), fill=(32, 98, 175))
    draw.text((952, 63), "大贴水事件", fill=(55, 65, 80), font=_font(17))
    draw.rectangle((1090, 68, 1114, 86), fill=(155, 164, 178))
    draw.text((1122, 63), "全样本", fill=(55, 65, 80), font=_font(17))
    draw.text((105, 715), "信号在收盘后形成，按下一交易日收盘进入；连续信号只计算一次。", fill=(92, 101, 115), font=_font(18))
    path.parent.mkdir(parents=True, exist_ok=True)
    image.save(path)


def _coverage(basis_rows: Sequence[dict], spot_rows: Sequence[dict]) -> dict:
    if not basis_rows:
        return {"coverage": 0, "futures_dates": 0, "spot_dates_in_range": 0, "duplicates": 0}
    futures_dates = sorted({row["date"] for row in basis_rows})
    minimum, maximum = futures_dates[0], futures_dates[-1]
    covered_spot_dates = {row["date"] for row in spot_rows if minimum <= row["date"] <= maximum}
    listing_date = dt.date(2015, 4, 16)
    listing_spot_dates = {row["date"] for row in spot_rows if listing_date <= row["date"] <= maximum}
    pairs = [(row["date"], row["symbol"]) for row in basis_rows]
    return {
        "start_date": minimum,
        "end_date": maximum,
        "futures_dates": len(futures_dates),
        "listing_date": listing_date,
        "spot_dates_in_covered_range": len(covered_spot_dates),
        "covered_range_coverage": (
            len(set(futures_dates) & covered_spot_dates) / len(covered_spot_dates) if covered_spot_dates else 0
        ),
        "spot_dates_since_listing": len(listing_spot_dates),
        "coverage": len(set(futures_dates) & listing_spot_dates) / len(listing_spot_dates) if listing_spot_dates else 0,
        "meets_99pct_since_listing": (
            len(set(futures_dates) & listing_spot_dates) / len(listing_spot_dates) >= 0.99 if listing_spot_dates else False
        ),
        "duplicates": len(pairs) - len(set(pairs)),
    }


def build_outputs(
    basis_rows: Sequence[dict],
    spot_rows: Sequence[dict],
    source_meta: dict,
    crosscheck: dict,
    output_dir: Path,
) -> dict:
    output_dir.mkdir(parents=True, exist_ok=True)
    thresholds = summarize_thresholds(basis_rows)
    seasonal_thresholds = summarize_seasonal_thresholds(basis_rows)
    direction_events, direction_summary = direction_event_study(basis_rows, spot_rows)
    capture_events, capture_summary = basis_capture_study(basis_rows, spot_rows)
    latest = latest_contracts(basis_rows)
    coverage = _coverage(basis_rows, spot_rows)

    save_csv(basis_rows, output_dir / "ih_basis_history.csv", BASIS_FIELDS)
    save_csv(spot_rows, output_dir / "sse50_spot_history.csv", ("date", "open", "high", "low", "close", "volume", "amount", "source"))
    save_csv(thresholds, output_dir / "thresholds_by_tenor.csv", tuple(thresholds[0].keys()) if thresholds else ("slot",))
    save_csv(
        seasonal_thresholds,
        output_dir / "seasonal_thresholds.csv",
        tuple(seasonal_thresholds[0].keys()) if seasonal_thresholds else ("slot", "calendar_month"),
    )
    save_csv(direction_events, output_dir / "direction_events.csv", tuple(direction_events[0].keys()) if direction_events else ("signal_date",))
    save_csv(direction_summary, output_dir / "direction_summary.csv", tuple(direction_summary[0].keys()) if direction_summary else ("horizon",))
    save_csv(capture_events, output_dir / "basis_capture_events.csv", tuple(capture_events[0].keys()) if capture_events else ("signal_date",))
    save_csv(capture_summary, output_dir / "basis_capture_summary.csv", tuple(capture_summary[0].keys()) if capture_summary else ("cost_bps_per_side",))

    chart_errors = []
    try:
        draw_basis_history(basis_rows, output_dir / "basis_history.png")
        draw_threshold_chart(thresholds, output_dir / "thresholds_by_tenor.png")
        draw_forward_returns(direction_summary, output_dir / "forward_returns.png")
    except Exception as exc:
        chart_errors.append(str(exc))

    direction_by_horizon = {row["horizon"]: row for row in direction_summary}
    direction_supported = all(
        direction_by_horizon.get(horizon, {}).get("signal_mean") is not None
        and direction_by_horizon[horizon]["signal_mean"] > direction_by_horizon[horizon]["baseline_mean"]
        and (direction_by_horizon[horizon].get("signal_mean_ci95_low") or -1) > 0
        for horizon in (20, 60)
    )
    gross_capture = next((row for row in capture_summary if row["cost_bps_per_side"] == 0), None)
    capture_supported = bool(
        gross_capture
        and gross_capture.get("mean") is not None
        and gross_capture["mean"] > 0
        and (gross_capture.get("mean_ci95_low") or -1) > 0
    )
    incomplete_history = not coverage.get("meets_99pct_since_listing", False)
    if direction_supported and capture_supported:
        conclusion = "历史样本同时支持方向择时和基差收敛，但仍需结合风险承受能力使用。"
        actionable = True
    elif capture_supported:
        conclusion = "历史样本支持基差收敛价值，但不足以证明大贴水是稳定的方向性买点。"
        actionable = True
    else:
        conclusion = "贴水可以达到历史极端，但现有样本尚不能把它视为稳定投资信号；监控仅作行情提示。"
        actionable = False
    if incomplete_history:
        conclusion = (
            f"当前免费逐合约数据从{coverage.get('start_date')}开始，尚未覆盖2015年上市初期；"
            "以下结论仅适用于已覆盖样本。" + conclusion
        )
        actionable = False

    summary = {
        "generated_at": dt.datetime.now(dt.timezone(dt.timedelta(hours=8))),
        "coverage": coverage,
        "data_sources": source_meta,
        "spot_crosscheck": crosscheck,
        "latest_contracts": latest,
        "thresholds": thresholds,
        "seasonal_thresholds": seasonal_thresholds,
        "direction_summary": direction_summary,
        "basis_capture_summary": capture_summary,
        "direction_supported": direction_supported,
        "basis_capture_supported": capture_supported,
        "actionable_evidence": actionable,
        "incomplete_history": incomplete_history,
        "conclusion": conclusion,
        "chart_errors": chart_errors,
    }
    (output_dir / "latest_summary.json").write_text(
        json.dumps(_json_safe(summary), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    write_markdown_report(summary, output_dir / "research_report.md")
    return summary


def write_markdown_report(summary: dict, path: Path) -> None:
    coverage = summary["coverage"]
    lines = [
        "# IH 贴水历史区间研究报告",
        "",
        f"- 生成时间：{summary['generated_at'].isoformat(timespec='seconds')}",
        f"- 样本区间：{coverage.get('start_date', '—')} 至 {coverage.get('end_date', '—')}",
        f"- 自2015-04-16上市以来覆盖率：{coverage.get('coverage', 0) * 100:.2f}%",
        f"- 已覆盖区间内部完整率：{coverage.get('covered_range_coverage', 0) * 100:.2f}%",
        f"- IH 数据源：{summary['data_sources'].get('futures_source', 'unknown')}",
        f"- 上证50现货交叉核验：{'通过' if summary['spot_crosscheck'].get('passed') else '未通过/样本不足'}",
        "",
        "> 结论：" + summary["conclusion"],
        "",
        "## 多大算大",
        "",
        "| 期限 | P75较大(点) | P90大(点) | P95极端(点) | P75年化 | P90年化 | P95年化 |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for row in summary["thresholds"]:
        lines.append(
            f"| {row['slot_zh']} | {_num(row['basis_points_p75'])} | {_num(row['basis_points_p90'])} | "
            f"{_num(row['basis_points_p95'])} | {_pct(row['annualized_p75'])} | "
            f"{_pct(row['annualized_p90'])} | {_pct(row['annualized_p95'])} |"
        )
    lines.extend(
        [
            "",
            "说明：点数阈值会随指数点位和期限变化；跨合约比较应优先看年化贴水率与同期限分位。",
            "",
            "## 最新四合约",
            "",
            "| 合约 | 期限 | 到期剩余日 | 贴水点数 | 贴水率 | 年化贴水率 | 滚动3年分位 | 扩展历史分位 | 同月份分位 | 等级 | 提醒 |",
            "|---|---|---:|---:|---:|---:|---:|---:|---:|---|---|",
        ]
    )
    for row in summary["latest_contracts"]:
        lines.append(
            f"| {row['symbol']} | {row['slot_zh']} | {row['dte']} | {_num(row['basis_points'])} | "
            f"{_pct(row['basis_pct'])} | {_pct(row.get('annualized_basis_pct'))} | "
            f"{_num(row.get('rolling_3y_percentile'), 1)} | {_num(row.get('expanding_percentile'), 1)} | "
            f"{_num(row.get('seasonal_percentile'), 1)} | "
            f"{row['grade']} | {'触发' if row.get('signal') else '否'} |"
        )
    lines.extend(
        [
            "",
            "## 大贴水后的方向收益",
            "",
            "| 持有期 | 事件数 | 信号平均 | 信号中位数 | 信号胜率 | 全样本平均 | 相对差异 | 95%均值区间 |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    for row in summary["direction_summary"]:
        lines.append(
            f"| {row['horizon']}日 | {row['signal_count']} | {_pct(row['signal_mean'])} | {_pct(row['signal_median'])} | "
            f"{_pct(row['signal_win_rate'])} | {_pct(row['baseline_mean'])} | {_pct(row['mean_excess_vs_baseline'])} | "
            f"{_pct(row.get('signal_mean_ci95_low'))} ～ {_pct(row.get('signal_mean_ci95_high'))} |"
        )
    lines.extend(
        [
            "",
            "## 基差收敛收益",
            "",
            "| 单边成本 | 事件数 | 平均相对现货收益 | 中位数 | 正收益比例 | 95%均值区间 |",
            "|---:|---:|---:|---:|---:|---|",
        ]
    )
    for row in summary["basis_capture_summary"]:
        lines.append(
            f"| {row['cost_bps_per_side']:.0f} bp | {row['count']} | {_pct(row['mean'])} | {_pct(row['median'])} | "
            f"{_pct(row['win_rate'])} | {_pct(row.get('mean_ci95_low'))} ～ {_pct(row.get('mean_ci95_high'))} |"
        )
    lines.extend(
        [
            "",
            "## 口径与限制",
            "",
            "- 信号使用期货收盘价与上证50现货收盘价，信号形成后的下一交易日才进入，避免未来数据泄漏。",
            "- 连续信号日合并为一个事件；年化指标不用于距交割不足5天的合约。",
            "- 流动性按持仓量排序，只允许当日前两名合约触发提醒。",
            "- 当前免费新浪合约源的结算价字段为0时留空，不以收盘价冒充结算价；官方中金所月包可访问后会自动优先使用。",
            "- Bootstrap区间只衡量历史事件样本的不确定性，不代表未来收益保证。",
            "- 本研究是行情统计工具，不构成投资建议，也不包含个性化杠杆或仓位建议。",
            "",
            "![年化贴水历史](basis_history.png)",
            "",
            "![各期限阈值](thresholds_by_tenor.png)",
            "",
            "![未来收益](forward_returns.png)",
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
