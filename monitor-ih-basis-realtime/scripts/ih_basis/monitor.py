from __future__ import annotations

import datetime as dt
import email.message
import json
import os
import smtplib
import ssl
from pathlib import Path
from typing import Iterable, Optional

from .data import DEFAULT_CACHE_DIR, DEFAULT_OUTPUT_DIR
from .pipeline import run_research


CONFIG_PATH = Path(__file__).resolve().parent / "config.env"
STATE_PATH = DEFAULT_OUTPUT_DIR / "monitor_state.json"


def load_env_file(path: Path = CONFIG_PATH) -> None:
    if not path.exists():
        return
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("'\"")
        if key and key not in os.environ:
            os.environ[key] = value


def missing_smtp_env() -> list[str]:
    return [name for name in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "MAIL_TO") if not os.getenv(name)]


def send_email(subject: str, body: str, attachments: Iterable[Path] = ()) -> None:
    missing = missing_smtp_env()
    if missing:
        raise RuntimeError("SMTP environment is missing: " + ", ".join(missing))
    message = email.message.EmailMessage()
    message["Subject"] = subject
    message["From"] = os.getenv("MAIL_FROM") or os.environ["SMTP_USER"]
    message["To"] = os.environ["MAIL_TO"]
    message.set_content(body)
    for attachment in attachments:
        if not attachment.exists():
            continue
        data = attachment.read_bytes()
        maintype, subtype = ("image", "png") if attachment.suffix.lower() == ".png" else ("application", "octet-stream")
        message.add_attachment(data, maintype=maintype, subtype=subtype, filename=attachment.name)
    host = os.environ["SMTP_HOST"]
    port = int(os.environ["SMTP_PORT"])
    if os.getenv("SMTP_SSL", "auto").lower() in ("1", "true", "yes") or port == 465:
        with smtplib.SMTP_SSL(host, port, context=ssl.create_default_context(), timeout=30) as smtp:
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            smtp.send_message(message)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=ssl.create_default_context())
            smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASSWORD"])
            smtp.send_message(message)


def _load_state(path: Path) -> dict:
    if not path.exists():
        return {"failure_count": 0, "last_alert_key": None}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return {"failure_count": 0, "last_alert_key": None}


def _save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


def run_monitor(
    source: str = "auto",
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    dry_run: bool = False,
) -> dict:
    load_env_file()
    state_path = output_dir / "monitor_state.json"
    state = _load_state(state_path)
    try:
        summary = run_research(
            start=dt.date(2015, 4, 16),
            end=dt.date.today(),
            source=source,
            output_dir=output_dir,
            cache_dir=cache_dir,
        )
        alerts = [row for row in summary["latest_contracts"] if row.get("signal")]
        latest_date = summary["coverage"].get("end_date")
        alert_key = f"{latest_date}:{','.join(row['symbol'] for row in alerts)}" if alerts else None
        email_status = "NOT_REQUIRED"
        email_message = "最新四合约没有满足提醒条件。"
        if alerts and alert_key != state.get("last_alert_key"):
            details = "\n".join(
                f"{row['symbol']} {row['slot_zh']}：贴水{row['basis_points']:.1f}点，"
                f"年化{row['annualized_basis_pct'] * 100:.2f}%，滚动3年分位{row['rolling_3y_percentile']:.1f}%"
                for row in alerts
            )
            subject = f"IH 大贴水提醒 {latest_date}: " + ", ".join(row["symbol"] for row in alerts)
            body = (
                "IH 合约触发大贴水提醒。\n\n"
                + details
                + "\n\n条件：滚动3年≥P90、扩展历史≥P75、持仓量前两名、距交割不少于5天。"
                + "\n本提醒只做行情统计，不构成投资建议。"
            )
            if dry_run:
                email_status = "DRY_RUN"
                email_message = f"Would send: {subject}"
            elif missing := missing_smtp_env():
                email_status = "SMTP_NOT_CONFIGURED"
                email_message = "已触发提醒，但缺少SMTP配置：" + ", ".join(missing)
            else:
                send_email(
                    subject,
                    body,
                    attachments=[output_dir / "basis_history.png", output_dir / "research_report.md"],
                )
                email_status = "SENT"
                email_message = subject
                state["last_alert_key"] = alert_key
        elif alerts:
            email_status = "ALREADY_SENT"
            email_message = "本交易日相同合约提醒已经发送。"
        state["failure_count"] = 0
        _save_state(state_path, state)
        monitor_summary = {
            "generated_at": summary["generated_at"],
            "latest_date": latest_date,
            "alerts": alerts,
            "email_status": email_status,
            "email_message": email_message,
            "conclusion": summary["conclusion"],
        }
        safe = json.loads(json.dumps(monitor_summary, default=lambda value: value.isoformat(), ensure_ascii=False))
        (output_dir / "monitor_summary.json").write_text(json.dumps(safe, ensure_ascii=False, indent=2), encoding="utf-8")
        lines = [
            "# IH 贴水每日监控",
            "",
            f"- 最新交易日：{latest_date}",
            f"- 提醒状态：{email_status}",
            f"- 说明：{email_message}",
            f"- 研究结论：{summary['conclusion']}",
            "",
            "完整结果见 [research_report.md](research_report.md)。",
        ]
        (output_dir / "monitor_summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        return monitor_summary
    except Exception as exc:
        state["failure_count"] = int(state.get("failure_count", 0)) + 1
        state["last_error"] = str(exc)
        _save_state(state_path, state)
        if state["failure_count"] >= 3 and not missing_smtp_env():
            send_email("IH贴水监控连续失败", f"连续失败 {state['failure_count']} 次。\n\n错误：{exc}")
        raise
