from __future__ import annotations

import argparse
import html
import json
import logging
import os
import shutil
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence

import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TELEGRAM_API_TMPL = "https://api.telegram.org/bot{token}/sendMessage"


def _format_currency(value: int) -> str:
    abs_val = abs(value)
    sign = "-" if value < 0 else ""
    if abs_val >= 1_000_000_000:
        return f"{sign}${abs_val / 1_000_000_000:.2f}B"
    if abs_val >= 1_000_000:
        return f"{sign}${abs_val / 1_000_000:.1f}M"
    if abs_val >= 1_000:
        return f"{sign}${abs_val / 1_000:.0f}K"
    return f"{sign}${abs_val:,}"


def _format_quarter(date_str: str) -> str:
    parts = date_str.split("-")
    if len(parts) == 3 and parts[0].isdigit() and parts[1].isdigit():
        quarter = (int(parts[1]) - 1) // 3 + 1
        return f"{parts[0]} Q{quarter} ({date_str})"
    return date_str or "N/A"


def extract_substantive_snapshot(report: Mapping[str, Any]) -> Dict[str, Any]:
    """Return report payload excluding volatile timestamps for semantic change detection."""
    return {
        "funds": report.get("funds", {}),
        "consensus": report.get("consensus", {}),
        "include_options": report.get("metadata", {}).get("include_options", False),
    }


def has_substantive_report_changes(
    previous_report: Optional[Mapping[str, Any]],
    current_report: Mapping[str, Any],
) -> bool:
    """Return True if 13F portfolio or consensus data changed beyond metadata.generated_at."""
    if previous_report is None:
        return True
    return extract_substantive_snapshot(previous_report) != extract_substantive_snapshot(current_report)


def extract_top_new_entries(
    report: Mapping[str, Any],
    top_n: int = 5,
) -> List[Dict[str, Any]]:
    """Aggregate all NEW positions across funds and return the top N by fund count & value."""
    aggregated: Dict[str, Dict[str, Any]] = {}

    for fund in (report.get("funds") or {}).values():
        fund_name = str(fund.get("fund_name", ""))
        for pos in fund.get("positions") or []:
            if pos.get("status") != "NEW":
                continue
            key = str(pos.get("position_key") or pos.get("cusip") or "")
            if not key:
                continue
            entry = aggregated.setdefault(
                key,
                {
                    "position_key": key,
                    "cusip": str(pos.get("cusip", "")),
                    "ticker": str(pos.get("ticker", "")),
                    "name_of_issuer": str(pos.get("name_of_issuer", "")),
                    "new_fund_count": 0,
                    "total_value": 0,
                    "funds": [],
                },
            )
            entry["new_fund_count"] += 1
            entry["total_value"] += int(pos.get("curr_value") or 0)
            entry["funds"].append(fund_name)

    ranked = sorted(
        aggregated.values(),
        key=lambda item: (-item["new_fund_count"], -item["total_value"], item["ticker"]),
    )
    return ranked[:top_n]


def format_telegram_message(
    report: Mapping[str, Any],
    top_n: int = 5,
    dashboard_url: Optional[str] = None,
) -> str:
    """Build an HTML-formatted Telegram notification summarizing Top N new entries."""
    funds_dict = report.get("funds") or {}
    report_dates = sorted(
        str(f.get("current_report_date", ""))
        for f in funds_dict.values()
        if f.get("current_report_date")
    )
    latest_quarter = _format_quarter(report_dates[-1]) if report_dates else "N/A"
    fund_count = report.get("metadata", {}).get("total_funds_analyzed", len(funds_dict))
    consensus_count = report.get("consensus", {}).get("overall_count", 0)

    top_new = extract_top_new_entries(report, top_n=top_n)

    lines: List[str] = [
        "<b>[SEC 13F-HR 신규 공시 업데이트]</b>",
        f"• 기준 분기: {html.escape(latest_quarter)}",
        f"• 분석 펀드: {fund_count}개 · 공통 보유 종목: {consensus_count}개",
        "",
        f"<b>이번 분기 주요 신규 편입 Top {top_n}</b>",
    ]

    if not top_new:
        lines.append("• 신규 편입 종목이 없습니다.")
    else:
        for idx, item in enumerate(top_new, start=1):
            ticker = html.escape(item["ticker"])
            issuer = html.escape(item["name_of_issuer"])
            funds_str = html.escape(", ".join(item["funds"]))
            val_str = _format_currency(item["total_value"])
            lines.append(
                f"{idx}. <b>{ticker}</b> ({issuer})\n"
                f"   └ 신규 편입 {item['new_fund_count']}개 펀드 · 합산 {val_str}\n"
                f"   └ {funds_str}"
            )

    if dashboard_url:
        safe_url = html.escape(dashboard_url.strip(), quote=True)
        lines.extend(["", f'📊 <a href="{safe_url}">대시보드에서 전체 내역 보기</a>'])

    return "\n".join(lines)


def send_telegram_notification(
    report: Mapping[str, Any],
    bot_token: Optional[str] = None,
    chat_id: Optional[str] = None,
    top_n: int = 5,
    dashboard_url: Optional[str] = None,
    timeout: float = 15.0,
    session: Optional[requests.Session] = None,
) -> bool:
    """Send Telegram notification if credentials exist; safely skip otherwise.

    Returns True if a message was sent, False if skipped due to missing credentials.
    """
    token = (bot_token if bot_token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")).strip()
    target_chat = (chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")).strip()

    if not token or not target_chat:
        logger.info("TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID is not set; skipping Telegram notification.")
        return False

    message = format_telegram_message(
        report=report,
        top_n=top_n,
        dashboard_url=dashboard_url or os.environ.get("DASHBOARD_URL"),
    )

    client = session or requests.Session()
    url = TELEGRAM_API_TMPL.format(token=token)
    resp = client.post(
        url,
        json={
            "chat_id": target_chat,
            "text": message,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    logger.info("Sent Telegram 13F update notification successfully.")
    return True


def sync_report_if_changed(
    current_report_path: Path,
    previous_report_path: Optional[Path] = None,
    docs_report_path: Optional[Path] = None,
) -> bool:
    """Compare current report against previous snapshot (ignoring generated_at).

    If changed, syncs `current_report_path` to `docs_report_path` (when provided).
    If unchanged and `previous_report_path` exists, restores `current_report_path` so git diff stays clean.
    """
    with current_report_path.open("r", encoding="utf-8") as f:
        current_report = json.load(f)

    previous_report: Optional[Dict[str, Any]] = None
    if previous_report_path and previous_report_path.exists():
        with previous_report_path.open("r", encoding="utf-8") as f:
            previous_report = json.load(f)

    changed = has_substantive_report_changes(previous_report, current_report)

    if changed:
        if docs_report_path is not None:
            docs_report_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(current_report_path, docs_report_path)
    else:
        if previous_report_path and previous_report_path.exists():
            shutil.copy2(previous_report_path, current_report_path)
        if docs_report_path is not None and not docs_report_path.exists():
            docs_report_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(current_report_path, docs_report_path)

    return changed


def parse_args(argv: Optional[Sequence[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="SEC 13F-HR change detector and optional Telegram notifier"
    )
    parser.add_argument(
        "--report",
        type=Path,
        default=PROJECT_ROOT / "output" / "report_13f.json",
        help="Path to current report_13f.json",
    )
    parser.add_argument(
        "--check-diff",
        type=Path,
        default=None,
        help="Compare against previous report JSON (ignores generated_at) and print changed=true|false",
    )
    parser.add_argument(
        "--sync-docs",
        type=Path,
        default=None,
        help="Destination path inside docs/ to copy report_13f.json when changed",
    )
    parser.add_argument(
        "--notify",
        action="store_true",
        help="Send Telegram notification (skipped safely if env vars are unset)",
    )
    parser.add_argument(
        "--top-n",
        type=int,
        default=5,
        help="Number of top new entries to include in Telegram summary (default: 5)",
    )
    parser.add_argument(
        "--dashboard-url",
        type=str,
        default=None,
        help="Optional GitHub Pages dashboard URL to include in notification",
    )
    return parser.parse_args(argv)


def main(argv: Optional[Sequence[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    args = parse_args(argv)

    changed = True
    if args.check_diff is not None or args.sync_docs is not None:
        changed = sync_report_if_changed(
            current_report_path=args.report,
            previous_report_path=args.check_diff,
            docs_report_path=args.sync_docs,
        )
        print(f"changed={'true' if changed else 'false'}")

    if args.notify and changed:
        with args.report.open("r", encoding="utf-8") as f:
            report = json.load(f)
        try:
            send_telegram_notification(
                report=report,
                top_n=args.top_n,
                dashboard_url=args.dashboard_url,
            )
        except Exception as exc:
            # Never fail CI deployment if external Telegram API has transient issues
            logger.error("Telegram notification failed: %s", exc)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
