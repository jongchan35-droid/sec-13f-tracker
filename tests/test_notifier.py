from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

from src.notifier import (
    extract_top_new_entries,
    format_telegram_message,
    has_substantive_report_changes,
    send_telegram_notification,
    sync_report_if_changed,
)


def _sample_report(generated_at: str = "2026-12-27T00:00:00+00:00", extra_new: bool = False) -> dict:
    positions_a = [
        {
            "position_key": "023135106",
            "cusip": "023135106",
            "ticker": "AMZN",
            "name_of_issuer": "AMAZON COM INC",
            "status": "NEW",
            "curr_value": 200_000_000,
        },
        {
            "position_key": "594918104",
            "cusip": "594918104",
            "ticker": "MSFT",
            "name_of_issuer": "MICROSOFT CORP",
            "status": "HOLD",
            "curr_value": 500_000_000,
        },
    ]
    if extra_new:
        positions_a.append(
            {
                "position_key": "67066G104",
                "cusip": "67066G104",
                "ticker": "NVDA",
                "name_of_issuer": "NVIDIA CORP",
                "status": "NEW",
                "curr_value": 150_000_000,
            }
        )

    return {
        "metadata": {
            "generated_at": generated_at,
            "include_options": False,
            "total_funds_analyzed": 2,
        },
        "consensus": {
            "overall_count": 2,
            "overall": [],
            "by_group": {},
        },
        "funds": {
            "fund_a": {
                "fund_id": "fund_a",
                "fund_name": "Fund A",
                "current_report_date": "2026-09-30",
                "positions": positions_a,
            },
            "fund_b": {
                "fund_id": "fund_b",
                "fund_name": "Fund B",
                "current_report_date": "2026-09-30",
                "positions": [
                    {
                        "position_key": "023135106",
                        "cusip": "023135106",
                        "ticker": "AMZN",
                        "name_of_issuer": "AMAZON COM INC",
                        "status": "NEW",
                        "curr_value": 300_000_000,
                    },
                    {
                        "position_key": "037833100",
                        "cusip": "037833100",
                        "ticker": "AAPL",
                        "name_of_issuer": "APPLE INC",
                        "status": "NEW",
                        "curr_value": 100_000_000,
                    },
                ],
            },
        },
    }


def test_substantive_change_detection_ignores_timestamp() -> None:
    r1 = _sample_report(generated_at="2026-12-27T00:00:00+00:00", extra_new=False)
    r2 = _sample_report(generated_at="2026-12-28T09:00:00+00:00", extra_new=False)
    r3 = _sample_report(generated_at="2026-12-28T09:00:00+00:00", extra_new=True)

    assert has_substantive_report_changes(None, r1) is True
    assert has_substantive_report_changes(r1, r2) is False
    assert has_substantive_report_changes(r1, r3) is True


def test_sync_report_if_changed_preserves_and_syncs(tmp_path: Path) -> None:
    prev_path = tmp_path / "prev.json"
    curr_path = tmp_path / "report_13f.json"
    docs_path = tmp_path / "docs" / "data" / "report_13f.json"

    r1 = _sample_report(generated_at="2026-12-27T00:00:00+00:00", extra_new=False)
    r2_same_data = _sample_report(generated_at="2026-12-28T00:00:00+00:00", extra_new=False)

    prev_path.write_text(json.dumps(r1), encoding="utf-8")
    curr_path.write_text(json.dumps(r2_same_data), encoding="utf-8")

    # Unchanged semantically -> returns False and restores previous timestamped file
    assert sync_report_if_changed(curr_path, prev_path, docs_path) is False
    assert json.loads(curr_path.read_text(encoding="utf-8"))["metadata"]["generated_at"] == "2026-12-27T00:00:00+00:00"
    assert docs_path.exists()

    # Substantive change -> returns True and updates docs copy
    r3_changed = _sample_report(generated_at="2026-12-29T00:00:00+00:00", extra_new=True)
    curr_path.write_text(json.dumps(r3_changed), encoding="utf-8")
    assert sync_report_if_changed(curr_path, prev_path, docs_path) is True
    assert json.loads(docs_path.read_text(encoding="utf-8"))["metadata"]["generated_at"] == "2026-12-29T00:00:00+00:00"


def test_extract_top_new_entries_and_telegram_formatting() -> None:
    report = _sample_report(extra_new=True)
    top = extract_top_new_entries(report, top_n=5)

    assert [item["ticker"] for item in top] == ["AMZN", "NVDA", "AAPL"]
    assert top[0]["new_fund_count"] == 2
    assert top[0]["total_value"] == 500_000_000

    msg = format_telegram_message(report, top_n=5, dashboard_url="https://example.github.io/sec-13f-tracker/")
    assert "2026 Q3 (2026-09-30)" in msg
    assert "<b>AMZN</b>" in msg
    assert "신규 편입 2개 펀드" in msg
    assert "https://example.github.io/sec-13f-tracker/" in msg


def test_send_telegram_notification_skips_when_env_missing(monkeypatch) -> None:
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_CHAT_ID", raising=False)

    mock_session = MagicMock()
    sent = send_telegram_notification(_sample_report(), session=mock_session)
    assert sent is False
    mock_session.post.assert_not_called()


def test_send_telegram_notification_posts_when_configured() -> None:
    mock_session = MagicMock()
    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_session.post.return_value = mock_resp

    sent = send_telegram_notification(
        _sample_report(),
        bot_token="dummy-token",
        chat_id="123456",
        session=mock_session,
    )
    assert sent is True
    assert mock_session.post.call_count == 1
    args, kwargs = mock_session.post.call_args
    assert "botdummy-token/sendMessage" in args[0]
    assert kwargs["json"]["chat_id"] == "123456"
    assert kwargs["json"]["parse_mode"] == "HTML"
